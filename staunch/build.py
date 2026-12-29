"""Compile a Chialisp source, many times, with the installed native compiler, and collect every distinct result.

This is the path for `--fence-only`, `--unfenced` and recipes that name an older
compiler. By default a recipe compiles in the sealed box instead (`box.py`), which
shares this file's errors and results.

Three facts about the compiler shape this file:

1. **It is not always deterministic.** `clvm_tools_rs` can turn one source into
   more than one program, because it orders some of its work through hash
   tables seeded at random when the process starts. So every compile runs in a
   new process, as it would on a different machine, and Staunch keeps every
   variant it sees rather than the first.

2. **How you call it matters.** Staunch calls `compile_clvm`, the function
   Chia's own build uses. The `run` command can give different bytes: on
   Chia's own `cat_v2.clsp` it does, while `compile_clvm` reproduces the
   published puzzle exactly. `run` also reports some failures, such as a
   missing include, as text on stdout with exit code 0; `compile_clvm` raises.

3. **The source is untrusted, and the compiler lets it read and write files.**
   While compiling, a source can read any file the user can, and write one. So
   each compile runs behind a file fence (`_fence_child.py`, Linux Landlock)
   that lets it read only the project's own files (the source, the include
   folders and any `readable` folder) and write only a scratch folder.
"""
from __future__ import annotations

import collections
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

COMPILER = "clvm_tools_rs"
# The default limit on one compile. Honest sources can be slow: one real one takes about six minutes.
COMPILE_SECONDS = 600
LONGEST_WAIT = 1_000_000       # seconds; the system cannot wait for much more than twice this

# Run in a fresh Python process for each compile; see points 1 and 3 above.
_CHILD = Path(__file__).with_name("_fence_child.py").read_text(encoding="utf-8")
_COMPILE_ERROR, _NO_FENCE = 3, 4       # the child's exit codes
# How the compiler, or the system through it, says that it could not get at a file.
_FILE_FAILURE = re.compile(r"Permission ?denied|os error \d|failed to (read|write|open)|could not find .+ to include",
                           re.IGNORECASE)


class BuildError(Exception):
    """The source did not compile."""


class FenceUnavailable(BuildError):
    """The compile could not be fenced, so it was not run."""


@dataclass(frozen=True)
class Variant:
    """One distinct program the source compiled to, and how often."""
    program: bytes   # serialized CLVM
    count: int


def compiler_version() -> str:
    """The installed compiler's version, for example "0.4.0"."""
    return metadata.version(COMPILER)


def compile_once(source: Path, include: list[Path], *, readable: Path | None = None, fenced: bool = True,
                 timeout: float = COMPILE_SECONDS) -> bytes:
    """Compile `source` in a fresh process and scratch folder; return the program.

    `readable` is one more folder the fenced compile may read, never write.
    `fenced=False` lets the source read and write any file the user can.
    A compile still running after `timeout` seconds is killed.
    """
    with tempfile.TemporaryDirectory(prefix="staunch-") as scratch:
        work = Path(scratch) / "work"
        work.mkdir()
        canary = Path(scratch) / "canary"      # outside `work`: the child tries its fence on it
        canary.write_text("canary")
        out = work / "out.hex"
        job = {"source": str(Path(source).absolute()), "include": [str(Path(p).absolute()) for p in include],
               "readable": None if readable is None else str(Path(readable).absolute()),
               "out": str(out), "work": str(work), "canary": str(canary), "fenced": fenced}
        try:
            done = subprocess.run(
                [sys.executable, "-c", _CHILD, json.dumps(job)],
                stdin=subprocess.DEVNULL, capture_output=True,
                text=True, errors="replace",       # a source can write any bytes to these pipes
                # An empty folder: a classic `include` falls back to the cwd. (`compile_clvm` writes
                # nothing there; it is the `run` tool that writes a symbol file.)
                cwd=work,
                timeout=min(timeout, LONGEST_WAIT),        # on expiry, `run` kills the child and waits for it
            )
        except subprocess.TimeoutExpired:
            raise too_slow(source, timeout) from None
        if done.returncode != 0:
            raise _failure(source, done, fenced)
        text = out.read_text().strip()
    try:
        return bytes.fromhex(text)
    except ValueError:
        raise BuildError(f"the compiler wrote something that is not a program for {source}: {text[:200]}") from None


def too_slow(source: Path, timeout: float) -> BuildError:
    return BuildError(
        f"the compile of {source} was stopped at the time limit of {timeout:.15g} seconds. Some honest "
        "sources are just slow (one real one takes about six minutes); --compile-timeout SECONDS raises "
        "the limit for each compile")


def no_fence(source: Path, said: str) -> FenceUnavailable:
    why = (said or "(no reason given)").splitlines()[0]
    return FenceUnavailable(
        f"the compile of {source} could not be fenced: {why}. Without the fence, a source can make the "
        "compiler read and write files anywhere you can, so it was not compiled. If you trust this source, "
        "--unfenced compiles without the fence")


def does_not_build(source: Path, said: str, *, confined: bool) -> BuildError:
    """The compiler's own complaint. `confined`: it could read only the project's own files."""
    message = f"compile failed for {source}: {said}"
    if confined and _FILE_FAILURE.search(said):
        message += "\nThe compile can read only the project's own files."
    return BuildError(message)


def tally(programs: list[bytes]) -> list[Variant]:
    """Each distinct program, most common first."""
    return [Variant(p, n) for p, n in collections.Counter(programs).most_common()]


def workers() -> int:
    """How many compiles to run at once."""
    return min(8, os.cpu_count() or 2)


def _failure(source: Path, done: subprocess.CompletedProcess, fenced: bool) -> BuildError:
    """The error for a child that did not exit with 0."""
    said = done.stderr.strip()
    if done.returncode == _NO_FENCE:
        return no_fence(source, said)
    if done.returncode < 0:
        try:
            name = signal.Signals(-done.returncode).name
        except ValueError:
            name = str(-done.returncode)
        said = f"the compiler was killed by signal {name}" + (f": {said}" if said else "")
    return does_not_build(source, said or f"the compiler exited with code {done.returncode}",
                          confined=fenced and done.returncode == _COMPILE_ERROR)


def compile_many(source: Path, include: list[Path], times: int = 16, *, readable: Path | None = None,
                 fenced: bool = True, timeout: float = COMPILE_SECONDS) -> list[Variant]:
    """Compile `times` times; return each distinct program, most common first.

    `timeout` limits each compile, not the whole run. Once one fails, no more are started.
    """
    if times < 1:
        raise ValueError("compile at least once")
    failed = threading.Event()

    def one(_) -> bytes | None:
        # Checked by the worker itself: cancelling from here would be too late for the next in line.
        if failed.is_set():
            return None     # never returned to the caller: `map` raises the failed compile's error
        try:
            return compile_once(source, include, readable=readable, fenced=fenced, timeout=timeout)
        except BaseException:
            failed.set()
            raise

    with ThreadPoolExecutor(max_workers=workers()) as pool:
        programs = list(pool.map(one, range(times)))
    return tally(programs)
