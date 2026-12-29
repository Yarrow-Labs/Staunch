"""One compile, in its own process, behind a Linux file fence (Landlock).

`build` passes this file's text to `python -c`, with one argument: the job, as
JSON. So it imports nothing from `staunch`.

A Chialisp source can make the compiler read and write files while it compiles.
The fence lets it read only the project's own files (the source, the include
folders and the job's `readable` folder) and write only a scratch folder.
The kernel enforces it, and it cannot be lifted once it is up.

The sealed box (`_box_child.py`) puts itself behind the same fence, with no scratch folder.

Exit codes, the only thing about the fence the parent trusts (a source can
write to stdout and stderr): 0 compiled, 3 compile error, 4 no fence.
"""
import ctypes
import errno
import json
import os
import platform
import sys

COMPILE_ERROR, NO_FENCE = 3, 4

# Kernel ABI bits, from <linux/landlock.h>
WRITE_FILE, READ_FILE, READ_DIR = 1 << 1, 1 << 2, 1 << 3
REMOVE_FILE, MAKE_REG = 1 << 5, 1 << 8
REFER, TRUNCATE, IOCTL_DEV, RESOLVE_UNIX = 1 << 13, 1 << 14, 1 << 15, 1 << 16
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446      # system call numbers
# the machines on which the system calls have those numbers
MACHINES = {"x86_64", "aarch64", "armv7l", "armv8l", "i386", "i686", "riscv64", "ppc64le", "s390x", "loongarch64"}


class FenceError(Exception):
    """The fence could not be put up, or did not hold when tried."""


class RulesetAttr(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scope", ctypes.c_uint64)]


class PathBeneath(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int32)]


def _libc():
    # Loaded on use: this file must also run, unfenced, where there is no libc to load this way.
    return ctypes.CDLL(None, use_errno=True)


def _call(what, number, *args) -> int:
    syscall = _libc().syscall
    syscall.restype = ctypes.c_long
    got = syscall(ctypes.c_long(number), *args)
    if got < 0:
        e = ctypes.get_errno()
        raise FenceError(f"{what}: {errno.errorcode.get(e, e)} ({os.strerror(e)})")
    return got


def landlock_abi() -> int:
    """The Landlock version this kernel offers."""
    if not sys.platform.startswith("linux") or platform.machine() not in MACHINES:
        raise FenceError(f"no Landlock on {sys.platform}/{platform.machine()}")
    return _call("probing Landlock", CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1))


def restrict(read: list[str], write: str | None) -> int:
    """Let this thread, and all it starts, read `read` and read and write `write` (None: nothing) only."""
    abi = landlock_abi()
    fs = (1 << 13) - 1
    if abi >= 2:
        fs |= REFER
    if abi >= 3:
        fs |= TRUNCATE
    if abi >= 5:
        fs |= IOCTL_DEV
    if abi >= 9:
        fs |= RESOLVE_UNIX
    attr = RulesetAttr(fs, 3 if abi >= 4 else 0, 3 if abi >= 6 else 0)     # also no TCP, signals or sockets outward
    size = 24 if abi >= 6 else 16 if abi >= 4 else 8
    rules = _call("creating the ruleset", CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    try:
        allowed = [(path, READ_FILE | READ_DIR) for path in read]
        if write is not None:
            allowed.append((write, READ_FILE | READ_DIR | WRITE_FILE | MAKE_REG | REMOVE_FILE | TRUNCATE))
        for path, access in allowed:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)   # follows symlinks: the rule is on the target
            except FileNotFoundError:
                continue                                       # nothing there to allow
            try:
                if not os.path.isdir(path):
                    access &= READ_FILE | WRITE_FILE | TRUNCATE    # folder rights on a file are EINVAL
                rule = PathBeneath(access & fs, fd)
                _call(f"allowing {path}", ADD_RULE, ctypes.c_int(rules), ctypes.c_int(1), ctypes.byref(rule),
                      ctypes.c_uint32(0))
            finally:
                os.close(fd)
        zero = ctypes.c_ulong(0)
        if _libc().prctl(38, ctypes.c_ulong(1), zero, zero, zero) != 0:     # PR_SET_NO_NEW_PRIVS
            raise FenceError("prctl(PR_SET_NO_NEW_PRIVS) failed")
        _call("applying the ruleset", RESTRICT_SELF, ctypes.c_int(rules), ctypes.c_uint32(0))
    finally:
        os.close(rules)
    return abi


def _refused(path, flags) -> bool:
    try:
        os.close(os.open(path, flags, 0o600))
    except OSError as e:
        return e.errno == errno.EACCES
    return False


def fence(read: list[str], write: str | None, canary: str) -> int:
    """`restrict`, then prove it on `canary`, a file that could be read and written until now."""
    landlock_abi()      # first, so a machine without Landlock is told just that
    if len(os.listdir("/proc/self/task")) != 1:
        raise FenceError("a thread was already running; it would stay outside the fence")
    os.close(os.open(canary, os.O_RDWR))           # control: without a fence this works
    abi = restrict(read, write)
    if not _refused(canary, os.O_WRONLY) or not _refused(canary + ".new", os.O_WRONLY | os.O_CREAT):
        raise FenceError("a write outside the scratch folder was not refused")
    real = os.path.realpath(canary)
    covered = any(os.path.commonpath([real, folder]) == folder for folder in map(os.path.realpath, read))
    if not covered and not _refused(canary, os.O_RDONLY):
        raise FenceError("a read outside the allowed folders was not refused")
    return abi


def main() -> None:
    job = json.loads(sys.argv[1])
    # Imported before the fence, so the fence need not allow Python's or the system's own files.
    try:
        import clvm_tools_rs
    except ImportError as e:
        sys.exit(f"the compiler could not be imported: {e}")       # exit code 1: not a fence problem
    if job["fenced"]:
        try:
            read = [job["source"], *job["include"]]
            if job["readable"] is not None:
                read.append(job["readable"])
            fence(read, job["work"], job["canary"])
        except (FenceError, OSError) as e:
            print(e, file=sys.stderr)
            sys.exit(NO_FENCE)
    try:
        clvm_tools_rs.compile_clvm(job["source"], job["out"], job["include"])
    except BaseException as e:      # a panic in the compiler is not an Exception
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(COMPILE_ERROR)


if __name__ == "__main__":
    main()
