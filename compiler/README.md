# The compiler module

`chialisp-wasi.wasm` is the Chialisp compiler (`clvm_tools_rs` 0.4.0, now named `chialisp`,
source unmodified) built to run inside a WebAssembly sandbox. `src/main.rs` is the small program
around it. This folder rebuilds the module byte for byte.

## Rebuild and check

You need x86_64 Linux with `curl`, `tar`, `xz`, `gzip`, `sha256sum` and a C compiler (`cc`,
for example the `gcc` and `libc6-dev` packages), network access and about 3 GB of free disk.

    ./build.sh /path/to/a/new/or/empty/folder

It downloads everything into that folder, builds, prints the module's SHA-256 and fails if it is
not the one in `SHA256`. The module is left in the folder as `chialisp-wasi.wasm`. Without a folder
it makes a temporary one. `--jobs N` limits the processors used. Delete the folder afterwards.

To check a module you already have:

    sha256sum chialisp-wasi.wasm
    cat SHA256

## What is pinned

| What | Version | Checked by |
|---|---|---|
| Compiler source | commit `a45aa191c4a074b9bc1cbdd305a8b289b4cf1ee8` (tag 0.4.0) | commit id, in `Cargo.toml` and `Cargo.lock` |
| Rust | 1.97.1, target `wasm32-wasip1` | SHA-256, in `build.sh` |
| wasi-sdk | 35.0, x86_64 Linux | SHA-256, in `build.sh` |
| Crates | as in `Cargo.lock`, the same versions as upstream's own lock file | checksums, `--locked` |

Your environment (`CARGO_HOME`, `RUSTFLAGS`, `CC` and so on) is cleared, and nothing outside the
new folder is used apart from the system's own tools. The C compiler only builds helpers that run
during the build, so its version does not change the module. The folder's name is replaced by
`/work` in the module. Its path may only hold letters, digits and `/ . _ + -`.

## Changing the driver

Any change to `src/`, `Cargo.toml`, `Cargo.lock` or the pinned versions changes the fingerprint.
Run `./build.sh --print-only FOLDER`, test the new module, then put the new value in `SHA256`.

## What the module does

Arguments are the source file and then the include folders. The compiled program is passed to the
host function `box.result`. Exit codes:

| Code | Meaning |
|---|---|
| 0 | compiled |
| 3 | compile error |
| 4 | the compiler panicked |
| 5 | out of memory |
| 6 | the host refused a file; standard error names the first one |

The compiler treats a file it cannot read as missing, and would take a file of the same name from a
later include folder. So any failure to open or read a file, other than "it is not there" or "it is
a folder", ends the compile.
