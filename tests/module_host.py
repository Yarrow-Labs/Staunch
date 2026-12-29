"""Run the compiler module under a host whose file calls can be made to fail, one at a time.

    python module_host.py MODULE FOLDER

A helper of test_module.py: FOLDER is filled with a small project, compiled once
for each case below, and the outcomes are printed as JSON. The file calls here
are the host's own, put in front of wasmtime's. It is a program of its own
because wasmtime's Python package can abort while an interpreter shuts down.
"""
import json
import os
import shutil
import sys
from pathlib import Path

import wasmtime as w

I32, I64 = w.ValType.i32(), w.ValType.i64()
EBADF, EINTR, EIO, EISDIR, ENOENT = 8, 27, 29, 31, 44       # as WASI numbers them
K = "inc1/k.clib"
SMALL = "((defconstant K 1))\n"
BIG = "(\n" + ("; " + "x" * 98 + "\n") * 5000 + "(defconstant K 1))\n"     # 500 kB: many reads


def project(folder, k1):
    """inc1/k.clib is `k1` (None: a folder of that name); inc2 has the decoy."""
    shutil.rmtree(folder, ignore_errors=True)
    for name in ("inc1", "inc2"):
        (folder / name).mkdir(parents=True)
    (folder / "main.clsp").write_text('(mod (X) (include "k.clib") (+ X K))')
    if k1 is None:
        (folder / K).mkdir()
    else:
        (folder / K).write_text(k1)
    (folder / "inc2" / "k.clib").write_text("((defconstant K 2))\n")


class Host:
    """One compile. `fault` is (call, file, which time, error number or negative: a size to claim)."""

    def __init__(self, folder, fault):
        self.folder, self.fault, self.hits, self.count, self.open = folder, fault, 0, {}, {}

    def fails(self, call, name):
        self.count[call, name] = nth = self.count.get((call, name), 0) + 1
        if self.fault and self.fault[:3] == (call, name, nth):
            self.hits += 1
            return self.fault[3]
        return 0

    def name(self, caller, at, size):
        return caller["memory"].read(caller, at, at + size).decode()

    def stat(self, path, size=None):
        kind = 3 if path.is_dir() else 4
        size = path.stat().st_size if size is None else size
        return bytes(16) + bytes([kind]) + bytes(7) + (1).to_bytes(8, "little") + size.to_bytes(8, "little") + bytes(24)

    def path_open(self, c, folder, look, at, size, flags, base, inheriting, fdflags, out):
        name = self.name(c, at, size)
        if e := self.fails("path_open", name):
            return e
        if not (self.folder / name).exists():
            return ENOENT
        fd = 100 + len(self.open)
        self.open[fd] = [name, 0]
        c["memory"].write(c, fd.to_bytes(4, "little"), out)
        return 0

    def path_filestat_get(self, c, folder, look, at, size, out):
        name = self.name(c, at, size)
        if e := self.fails("path_filestat_get", name):
            return e
        if not (self.folder / name).exists():
            return ENOENT
        c["memory"].write(c, self.stat(self.folder / name), out)
        return 0

    def fd_fdstat_get(self, c, fd, out):
        if e := self.fails("fd_fdstat_get", self.open[fd][0] if fd in self.open else "the project"):
            return e
        rights = b"\xff\xff\xff\x1f" + bytes(4)
        c["memory"].write(c, bytes([4 if fd in self.open else 3]) + bytes(7) + rights * 2, out)
        return 0

    def fd_filestat_get(self, c, fd, out):
        name = self.open[fd][0]
        e = self.fails("fd_filestat_get", name)
        if e > 0:
            return e
        c["memory"].write(c, self.stat(self.folder / name, -e if e else None), out)
        return 0

    def fd_read(self, c, fd, vectors, count, out):
        name, position = self.open[fd]
        if e := self.fails("fd_read", name):
            return e
        if (self.folder / name).is_dir():
            return EBADF
        at, size = (int.from_bytes(c["memory"].read(c, vectors + i, vectors + i + 4), "little") for i in (0, 4))
        data = (self.folder / name).read_bytes()[position:][:min(size, 1 << 16)]     # short reads, as real ones may be
        c["memory"].write(c, data, at)
        self.open[fd][1] += len(data)
        c["memory"].write(c, len(data).to_bytes(4, "little"), out)
        return 0

    def fd_close(self, c, fd):
        return 0


CALLS = {"path_open": [I32] * 5 + [I64] * 2 + [I32] * 2, "path_filestat_get": [I32] * 5, "fd_fdstat_get": [I32] * 2,
         "fd_filestat_get": [I32] * 2, "fd_read": [I32] * 4, "fd_close": [I32]}


def compile_once(engine, module, folder, fault):
    host, said, programs = Host(folder, fault), bytearray(), []
    store = w.Store(engine)
    store.set_limits(memory_size=1 << 30)
    wasi = w.WasiConfig()
    wasi.argv = ["compiler", "/p/main.clsp", "/p/inc1", "/p/inc2"]
    wasi.stderr_custom = lambda data: said.extend(data) and None
    wasi.preopen_dir(str(folder), "/p", False)
    store.set_wasi(wasi)
    linker = w.Linker(engine)
    linker.allow_shadowing = True
    linker.define_wasi()
    for call, types in CALLS.items():
        linker.define_func("wasi_snapshot_preview1", call, w.FuncType(types, [I32]), getattr(host, call),
                           access_caller=True)
    linker.define_func("box", "result", w.FuncType([I32, I32], []), access_caller=True,
                       func=lambda c, at, size: programs.append(bytes(c["memory"].read(c, at, at + size)).hex()))
    try:
        linker.instantiate(store, module).exports(store)["_start"](store)
        code = 0
    except w.ExitTrap as e:
        code = e.code
    return {"code": code, "programs": programs, "said": said.decode(errors="replace"), "hits": host.hits}


CASES = {       # name: (what inc1/k.clib is, the fault)
    "right": (SMALL, None),
    "right, big": (BIG, None),
    "decoy": (None, None),
    "read, first": (SMALL, ("fd_read", K, 1, EIO)),
    "read, later": (BIG, ("fd_read", K, 3, EIO)),
    "read, at the end": (BIG, ("fd_read", K, 9, EIO)),
    "read the source": (SMALL, ("fd_read", "main.clsp", 1, EIO)),
    "open": (SMALL, ("path_open", K, 1, EIO)),
    "look at the folder": (SMALL, ("fd_fdstat_get", "the project", 2, EIO)),
    "read interrupted": (SMALL, ("fd_read", K, 1, EINTR)),
    "open interrupted": (SMALL, ("path_open", K, 1, EINTR)),
    "size unknown": (BIG, ("fd_filestat_get", K, 1, EIO)),
    "size of 3 GB": (SMALL, ("fd_filestat_get", K, 1, -(3 << 30))),
    "a folder, other number": (None, ("fd_read", K, 1, EISDIR)),
}


def main():
    engine = w.Engine()
    module = w.Module.from_file(engine, sys.argv[1])
    folder, outcomes = Path(sys.argv[2]), {}
    for case, (k1, fault) in CASES.items():
        project(folder, k1)
        outcomes[case] = compile_once(engine, module, folder, fault)
    print(json.dumps(outcomes), flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
