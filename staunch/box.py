"""The sealed box: compile in a WebAssembly sandbox, behind the file fence.

`chialisp-wasi.wasm` is the Chialisp compiler, unmodified, built to run in a
sandbox (`compiler/` in the repository rebuilds it, byte for byte). The compiler
follows a source's wishes to read and write files; in the box there is nothing
to reach but the project's own files, read-only. The box and the fence protect
separately: a source would have to get through both.

This file is the parent's side. The server that does the work is `_box_child.py`.

The compiler takes a file it cannot read as missing, and then silently uses one
of the same name from a later include folder. So everything that stops the box
from reading a file (a link it does not follow, a lack of memory) ends the
compile, and each way a compile can end keeps its own message. None of them can
turn into "no match", and only the compiler's own complaints say that the source
does not build.
"""
from __future__ import annotations

import json
import platform
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path, PurePosixPath

from . import build

VERSION = "0.4.0"       # the compiler in the module
MODULE = Path(__file__).with_name("chialisp-wasi.wasm")
MODULE_SHA256 = "8471eef0003a697efd0809dbd96c12097eea843d4c76fa5a459b07def772d40b"
MEMORY_MB, MOST_MEMORY_MB = 1024, 4096      # for one compile; 4096 is all that a 32-bit module can address
LEAST_MEMORY_MB = 32                        # the module does not start with less

# Where the project is inside the box. A source can put this name into its program, so changing it
# changes what such a source compiles to. The compiler also looks for a plain relative name from "/",
# so the name must be one that no project uses for a folder of its own.
GUEST = "/staunch-sealed-project"

_CHILD = Path(__file__).with_name("_box_child.py").read_text(encoding="utf-8")
_FENCE = Path(__file__).with_name("_fence_child.py")
_NO_FENCE = 4           # the server's exit code


class BoxUnavailable(build.BuildError):
    """The sealed box could not run or broke down, so nothing is known about the source."""


def _unavailable(source: Path, why: str) -> BoxUnavailable:
    why = " ".join(why.split())[-600:]      # on one line; the last words are nearest to the cause
    return BoxUnavailable(
        f"the sealed box could not compile {source}: {why}. This says nothing about the source, and Staunch does "
        "not switch to another compiler by itself. --fence-only uses the installed native compiler, behind the "
        "file fence but without the box")


def _in_box(root: Path, path: Path) -> str:
    """The name `path`, which is written as a path under `root`, has inside the box."""
    return str(PurePosixPath(GUEST) / path.absolute().relative_to(root.absolute()))


@contextmanager
def opened(root: Path, source: Path, include: list[Path], *, timeout: float = build.COMPILE_SECONDS,
           memory: int = MEMORY_MB) -> Iterator[Callable[[int], list[build.Variant]]]:
    """Start a sealed box that holds the folder `root`; yield a function that compiles `source` in it `times` times.

    One server does every round, until the context ends. `timeout` (seconds) and
    `memory` (MB) limit each compile.
    """
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise _unavailable(source, f"it runs on x86_64 Linux only, and this is {platform.system()} "
                                   f"on {platform.machine()}")
    with tempfile.TemporaryDirectory(prefix="staunch-") as scratch:
        canary = Path(scratch) / "canary"       # the server tries its fence on it
        canary.write_text("canary")
        job = {"root": str(root.resolve()), "guest": GUEST, "argv": [_in_box(root, p) for p in (source, *include)],
               "module": str(MODULE), "sha256": MODULE_SHA256, "fence": str(_FENCE), "canary": str(canary),
               "seconds": min(timeout, build.LONGEST_WAIT), "memory": memory, "workers": build.workers()}
        errors = Path(scratch) / "errors"
        with open(errors, "wb") as stderr:
            server = subprocess.Popen([sys.executable, "-c", _CHILD, json.dumps(job)], text=True, cwd=scratch,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        try:
            yield partial(_compile_many, server, errors, root, source, timeout, memory)
        finally:
            _close(server)


def _close(server: subprocess.Popen) -> None:
    """End the server; its compiles end with it."""
    try:
        server.stdin.close()        # it stops what is running and exits when this closes
    except BrokenPipeError:
        pass
    try:
        server.wait(5)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait()
    finally:
        server.stdout.close()


def _compile_many(server: subprocess.Popen, errors: Path, root: Path, source: Path, timeout: float, memory: int,
                  times: int) -> list[build.Variant]:
    """One round. The first compile that does not give a program ends it."""
    if times < 1:
        raise ValueError("compile at least once")
    try:
        server.stdin.write(f"{times}\n")
        server.stdin.flush()
    except BrokenPipeError:
        pass            # the server has ended; reading from it, below, finds out why
    programs = []
    while len(programs) < times:
        line = server.stdout.readline()
        if not line.endswith("\n"):
            raise _server_ended(source, server.wait(), errors.read_text(errors="replace").strip())
        kind, said = json.loads(line)
        if kind != "ok":
            raise _stopped(source, kind, said.replace(GUEST, str(root)).strip(), timeout, memory)
        programs.append(bytes.fromhex(said))
    return build.tally(programs)


def _server_ended(source: Path, code: int, said: str) -> build.BuildError:
    if code == _NO_FENCE:
        return build.no_fence(source, said)
    if "No module named 'wasmtime'" in said:
        return _unavailable(source, "the Python package wasmtime is not installed (pip install wasmtime==51.0.0)")
    return _unavailable(source, said or f"its server ended with exit code {code}")


def _stopped(source: Path, kind: str, said: str, timeout: float, memory: int) -> build.BuildError:
    """The error for a compile that ended as `kind` (see `_box_child.py`), having said `said`."""
    if kind == "compile error":
        return build.does_not_build(source, said, confined=True)
    if kind == "panic":
        return build.does_not_build(source, f"the compiler crashed: {said}", confined=True)
    if kind == "time":
        return build.too_slow(source, timeout)
    if kind == "memory":
        return build.BuildError(
            f"the compile of {source} was stopped at the memory limit of {memory} MB. A source that never stops "
            "growing does this, and so does a very large file; for that, --compile-memory MB raises the limit for "
            f"each compile, up to {MOST_MEMORY_MB}")
    if kind == "stack":
        return build.BuildError(
            f"the compile of {source} was stopped because it ran out of stack. Its code nests too deeply, or "
            "something in it calls itself without end while it compiles. This limit cannot be raised; the source "
            "has to be made simpler")
    if kind == "refused":
        number, _, name = said.rpartition("a file was refused: errno ")[2].partition(": ")
        return build.BuildError(
            f"the compile of {source} was stopped because the sealed box refused it {name} (error {number}). "
            "The box can only read, and only the project's own files. A symlink must be relative and must not "
            "leave the project, not even to come back. Make such a link relative or put the file itself in its "
            "place, and check that you may read the file")
    return _unavailable(source, said or "no reason given")
