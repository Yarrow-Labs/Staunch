//! The Chialisp compiler (clvm_tools_rs, unmodified) as a WASI program.
//! Mirrors run_clvm_compilation in upstream's src/py/api.rs at 0.4.0.
//! Arguments: the source file, then the include folders. The compiled program goes to the
//! host's `box.result`. Exit codes: 0 ok, 3 compile error, 4 panic, 5 memory, 6 refused.
use clvm_tools_rs::classic::clvm_tools::clvmc::compile_clvm_text;
use clvm_tools_rs::compiler::{compiler::DefaultCompilerOpts, comptypes::CompilerOpts};
use clvmr::{allocator::Allocator, serde::node_to_bytes};
use std::alloc::{GlobalAlloc, Layout, System};
use std::collections::{BTreeMap, HashMap};
use std::ffi::CStr;
use std::rc::Rc;
use std::sync::Mutex;

#[link(wasm_import_module = "box")]
extern "C" { fn result(ptr: *const u8, len: usize); }
#[link(wasm_import_module = "wasi_snapshot_preview1")]
extern "C" { fn proc_exit(code: u32) -> !; }

const MEMORY: u32 = 5;
fn out_of_memory() -> ! { unsafe { proc_exit(MEMORY) } }

// Out of memory ends the compile at once: `fs::read` would otherwise return an
// error, which the compiler takes for a missing file.
struct Loud;
fn some(p: *mut u8) -> *mut u8 { if p.is_null() { out_of_memory() } p }
unsafe impl GlobalAlloc for Loud {
    unsafe fn alloc(&self, l: Layout) -> *mut u8 { some(System.alloc(l)) }
    unsafe fn alloc_zeroed(&self, l: Layout) -> *mut u8 { some(System.alloc_zeroed(l)) }
    unsafe fn realloc(&self, p: *mut u8, l: Layout, n: usize) -> *mut u8 { some(System.realloc(p, l, n)) }
    unsafe fn dealloc(&self, p: *mut u8, l: Layout) { System.dealloc(p, l) }
}
#[global_allocator]
static LOUD: Loud = Loud;

// The calls below are linked with --wrap (see build.sh), so that they pass through here.
// The compiler treats any file it cannot open or read as missing, and silently uses a
// same-named file from a later include folder. So a failure that native compiling would
// not have had (the host, not the project, withheld the file) must end the compile.
const OK: u16 = 0;
const INTR: u16 = 27; // std retries these
const ISDIR: u16 = 31; // native moves on too
const NOENT: u16 = 44;
const NOTDIR: u16 = 54;
const DIRECTORY: u8 = 3; // filetype in a WASI filestat

static REFUSED: Mutex<Option<String>> = Mutex::new(None); // the first refusal
static NAMES: Mutex<BTreeMap<i32, String>> = Mutex::new(BTreeMap::new()); // open file -> path

fn refuse(errno: u16, name: impl FnOnce() -> String) {
    let mut first = REFUSED.lock().unwrap();
    if first.is_none() { *first = Some(format!("a file was refused: errno {errno}: {}", name())) }
}
fn name_of(fd: i32) -> String {
    NAMES.lock().unwrap().get(&fd).cloned().unwrap_or_else(|| format!("file descriptor {fd}"))
}

/// The full name of `path` under the preopened folder `dir`.
unsafe fn full_name(dir: i32, path: *const u8) -> String {
    let path = CStr::from_ptr(path.cast()).to_string_lossy();
    let mut stat = [0u32; 2]; // tag, name length
    if __wasi_fd_prestat_get(dir, stat.as_mut_ptr()) == 0 {
        let mut base = vec![0u8; stat[1] as usize];
        if __wasi_fd_prestat_dir_name(dir, base.as_mut_ptr(), base.len()) == 0 {
            let base = String::from_utf8_lossy(&base);
            return format!("{}/{path}", base.trim_end_matches(['/', '\0']));
        }
    }
    path.into_owned()
}

#[repr(C, align(8))]
struct Filestat([u8; 64]);
impl Filestat {
    fn filetype(&self) -> u8 { self.0[16] }
    fn size(&self) -> u64 { u64::from_le_bytes(self.0[32..40].try_into().unwrap()) }
}

extern "C" {
    fn __wasi_fd_prestat_get(fd: i32, out: *mut u32) -> u16;
    fn __wasi_fd_prestat_dir_name(fd: i32, p: *mut u8, len: usize) -> u16;
    fn __real___wasi_path_open(dir: i32, lookup: u32, path: *const u8, oflags: u16, base: u64, inheriting: u64, fdflags: u16, out: *mut i32) -> u16;
    fn __real___wasi_path_filestat_get(dir: i32, lookup: u32, path: *const u8, out: *mut Filestat) -> u16;
    fn __real___wasi_fd_fdstat_get(fd: i32, out: *mut u8) -> u16;
    fn __real___wasi_fd_filestat_get(fd: i32, out: *mut Filestat) -> u16;
    fn __real___wasi_fd_read(fd: i32, iovs: *const Iovec, count: usize, read: *mut usize) -> u16;
    fn __real_realloc(p: *mut u8, size: usize) -> *mut u8;
}

#[no_mangle]
unsafe extern "C" fn __wrap___wasi_path_open(dir: i32, lookup: u32, path: *const u8, oflags: u16, base: u64, inheriting: u64, fdflags: u16, out: *mut i32) -> u16 {
    let e = __real___wasi_path_open(dir, lookup, path, oflags, base, inheriting, fdflags, out);
    match e {
        OK => { NAMES.lock().unwrap().insert(*out, full_name(dir, path)); }
        INTR | ISDIR | NOENT | NOTDIR => {}
        _ => refuse(e, || full_name(dir, path)),
    }
    e
}
#[no_mangle]
unsafe extern "C" fn __wrap___wasi_path_filestat_get(dir: i32, lookup: u32, path: *const u8, out: *mut Filestat) -> u16 {
    let e = __real___wasi_path_filestat_get(dir, lookup, path, out);
    if !matches!(e, OK | ISDIR | NOENT | NOTDIR) { refuse(e, || full_name(dir, path)) }
    e
}
// libc's open asks about the folder first and gives up, without path_open, if that fails.
#[no_mangle]
unsafe extern "C" fn __wrap___wasi_fd_fdstat_get(fd: i32, out: *mut u8) -> u16 {
    let e = __real___wasi_fd_fdstat_get(fd, out);
    if !matches!(e, OK | INTR) { refuse(e, || format!("the folder {}", full_name(fd, c"".as_ptr().cast()))) }
    e
}
// wasmtime refuses a single read of about 128 MiB, so ask for at most 1 MiB at a time.
// A read may always return less than was asked for; std then reads on.
const PIECE: usize = 1 << 20;
#[repr(C)]
#[derive(Clone, Copy)]
struct Iovec { at: *mut u8, len: usize }
#[no_mangle]
unsafe extern "C" fn __wrap___wasi_fd_read(fd: i32, iovs: *const Iovec, count: usize, read: *mut usize) -> u16 {
    let first = (0..count).map(|i| *iovs.add(i)).find(|v| v.len > 0);
    let piece = first.map(|v| Iovec { at: v.at, len: v.len.min(PIECE) });
    let (iovs, count) = match &piece { Some(v) => (v as *const Iovec, 1), None => (iovs, count) };
    let e = __real___wasi_fd_read(fd, iovs, count, read);
    if !matches!(e, OK | INTR) {
        // Reading a folder fails natively too. The host's error number for it varies, so ask.
        let mut stat = Filestat([0; 64]);
        let folder = __real___wasi_fd_filestat_get(fd, &mut stat) == 0 && stat.filetype() == DIRECTORY;
        if !folder { refuse(e, || name_of(fd)) }
    }
    e
}
// std sizes its buffer from this before reading. Above `isize::MAX` that fails without
// asking the allocator, so `Loud` would not see it and the file would be skipped.
// (An error from this call is ignored by std and the read goes on.)
#[no_mangle]
unsafe extern "C" fn __wrap___wasi_fd_filestat_get(fd: i32, out: *mut Filestat) -> u16 {
    let e = __real___wasi_fd_filestat_get(fd, out);
    if e == 0 && (*out).size() > isize::MAX as u64 { out_of_memory() }
    e
}
// libc allocates while resolving a path, behind `Loud`'s back. If that fails, no host
// call is made and the file would be skipped.
#[no_mangle]
unsafe extern "C" fn __wrap_realloc(p: *mut u8, size: usize) -> *mut u8 {
    let new = __real_realloc(p, size);
    if new.is_null() && size != 0 { out_of_memory() }
    new
}

fn refusal() -> Option<String> { REFUSED.lock().unwrap().clone() }

fn end(code: i32) -> ! {
    if let Some(why) = refusal() { eprintln!("{why}"); std::process::exit(6) }
    std::process::exit(code)
}

fn main() {
    std::panic::set_hook(Box::new(|p| { eprintln!("{p}"); end(4) }));
    let a: Vec<String> = std::env::args().skip(1).collect();
    let text = std::fs::read_to_string(&a[0]).unwrap_or_else(|e| { eprintln!("reading {}: {e}", a[0]); end(3) });
    let d: Rc<dyn CompilerOpts> = Rc::new(DefaultCompilerOpts::new(&a[0]));
    let opts = d.set_search_paths(&a[1..]);
    let mut al = Allocator::new();
    let mut sy = HashMap::new();
    let done = compile_clvm_text(&mut al, opts.clone(), &mut sy, &text, &a[0], true)
        .map_err(|e| e.format(&al, opts))
        .and_then(|n| node_to_bytes(&al, n).map_err(|e| e.to_string()));
    match done {
        Ok(b) => { if refusal().is_none() { unsafe { result(b.as_ptr(), b.len()) } } end(0) }
        Err(e) => { eprintln!("{e}"); end(3) }
    }
}
