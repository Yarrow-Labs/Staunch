"""The compile server of the sealed box: `box` passes this file's text to `python -c`.

The compiler is a WebAssembly module, and what it can reach is what this file
gives it: the project as one read-only folder, and a way to hand over a program
and an error text. No other file, no network, no other process.
In case that is ever broken out of, this process first puts itself behind the
same file fence as a native compile (`_fence_child.py`), with nothing to write.

Starting up takes most of a second, so one server does it once, and then forks a
process for each compile. Nothing is shared between compiles: each gets a new
instance of the module, with its own random numbers, because the compiler can
give different programs for one source and every one of them must be able to
show up.

argv[1] is the job, as JSON. Each line on stdin is a number of compiles to make;
each answer on stdout is a JSON line, [how it ended, program in hex or message].
A round ends early at the first compile that is not "ok". Exit codes: 0 done,
4 no fence, 5 no box.
"""
import ctypes
import hashlib
import importlib.util
import json
import os
import select
import signal
import sys
import threading
import time

OK, COMPILE_ERROR, PANIC, MEMORY, STACK, REFUSED, TIME, BOX = (
    "ok", "compile error", "panic", "memory", "stack", "refused", "time", "box")
ENDS = {3: COMPILE_ERROR, 4: PANIC, 5: MEMORY, 6: REFUSED}      # the module's exit codes
NO_FENCE, NO_BOX = 4, 5
STACK_BYTES = 16 << 20
SAID_MAX, PROGRAM_MAX = 1 << 16, 1 << 28
PR_SET_PDEATHSIG, PR_SET_DUMPABLE = 1, 4


def load_fence(path):
    """The module `_fence_child`, from its file: this process may not be able to import `staunch`."""
    spec = importlib.util.spec_from_file_location("_fence_child", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prctl(option, value):
    if ctypes.CDLL(None).prctl(option, *map(ctypes.c_ulong, (value, 0, 0, 0))) != 0:
        raise OSError(f"prctl({option}) failed")


def fork() -> int:
    """`os.fork`, but the child is killed when this process ends, however it ends."""
    parent = os.getpid()
    pid = os.fork()
    if not pid:
        try:
            prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
            if os.getppid() == parent:      # otherwise it had already gone, and no signal will come
                return 0
        except BaseException as e:
            print(e, file=sys.stderr, flush=True)
        os._exit(1)
    return pid


# --- preparing the module --------------------------------------------------------

def make_engine(w, *, parallel):
    config = w.Config()
    config.parallel_compilation = parallel
    config.max_wasm_stack = STACK_BYTES
    # The async stack size (2 MiB unless set) is a ceiling on max_wasm_stack. The package has no
    # public setter, and above the ceiling its Engine is a null pointer that crashes when used.
    from wasmtime import _ffi
    _ffi.wasmtime_config_async_stack_size_set(config.ptr(), STACK_BYTES + (1 << 20))
    engine = w.Engine(config)
    if not engine.ptr():
        raise RuntimeError("wasmtime refused the settings")
    return engine


def machine_code(w, wasm: bytes) -> bytes:
    """The module compiled for this processor, by a child, so that the threads that takes end with it.

    A process with threads cannot be forked safely. The code only ever travels
    through this pipe: on disk, another program could change it.
    """
    out, into = os.pipe()
    pid = fork()
    if not pid:
        try:
            with open(into, "wb") as f:
                f.write(w.Module(make_engine(w, parallel=True), wasm).serialize())
            os._exit(0)
        except BaseException as e:
            print(f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
        finally:
            os._exit(1)
    os.close(into)
    with open(out, "rb") as f:
        code = f.read()
    if os.waitpid(pid, 0)[1] != 0:
        raise RuntimeError("the compiler module could not be turned into machine code")
    return code


def prepare(job):
    """Fence this process and load the module: (wasmtime, engine, module). Exits if either cannot be done."""
    try:
        tasks = os.open("/proc/self/task", os.O_RDONLY)     # opened now: the fence refuses it later
        prctl(PR_SET_DUMPABLE, 0)       # no core dumps, and no other process of the user's may look inside
        import wasmtime as w
        with open(job["module"], "rb") as f:
            wasm = f.read()
        if hashlib.sha256(wasm).hexdigest() != job["sha256"]:
            raise RuntimeError(f"{job['module']} is not the compiler module this version of Staunch came with")
    except BaseException as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(NO_BOX)
    fence_child = load_fence(job["fence"])
    try:
        fence_child.fence([job["root"]], None, job["canary"])
    except (fence_child.FenceError, OSError) as e:
        print(e, file=sys.stderr)
        sys.exit(NO_FENCE)
    try:
        code = machine_code(w, wasm)
        engine = make_engine(w, parallel=False)
        module = w.Module.deserialize(engine, code)
        if len(os.listdir(tasks)) != 1:
            raise RuntimeError("a thread is running, so compiles cannot be forked safely")
        os.close(tasks)
    except BaseException as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(NO_BOX)
    return w, engine, module


# --- one compile -----------------------------------------------------------------

def mount(wasi, job):
    """All that the compiler can see of the file system: the project, read-only."""
    wasi.preopen_dir(job["root"], job["guest"], False)


def run_module(w, engine, module, job):
    """Compile once, in a new instance of the module: (how it ended, program or message)."""
    said, programs = bytearray(), []

    def err(data):
        said.extend(data[:SAID_MAX - len(said)])

    def result(caller, at, size):
        programs.append(bytes(caller["memory"].read(caller, at, at + size)) if size <= PROGRAM_MAX else None)

    store = w.Store(engine)
    store.set_limits(memory_size=job["memory"] << 20)
    wasi = w.WasiConfig()       # stdout is not connected: a program arrives through `result` only
    wasi.argv = ["compiler", *job["argv"]]
    wasi.stderr_custom = err
    mount(wasi, job)
    store.set_wasi(wasi)
    linker = w.Linker(engine)
    linker.define_wasi()
    i32 = w.ValType.i32()
    linker.define_func("box", "result", w.FuncType([i32, i32], []), result, access_caller=True)
    try:
        linker.instantiate(store, module).exports(store)["_start"](store)
        code = 0
    except w.ExitTrap as e:
        code = e.code
    except w.Trap as e:
        # The compiler keeps a second stack at the foot of its memory; running off it is out of bounds.
        if e.trap_code in (w.TrapCode.STACK_OVERFLOW, w.TrapCode.MEMORY_OUT_OF_BOUNDS):
            return STACK, b""
        return BOX, e.message.encode()[-2000:]
    if code != 0:
        return ENDS.get(code, BOX), bytes(said) or f"exit code {code}".encode()
    if len(programs) != 1 or not programs[0]:
        return BOX, b"the compiler ended without handing over one program of a reasonable size"
    return OK, programs[0]


def compile_and_tell(w, engine, module, job, out):
    """In a compile's own process: compile, and write the outcome to the pipe `out`."""
    outcome = [(BOX, b"nothing came back")]

    def run():
        try:
            outcome[0] = run_module(w, engine, module, job)
        except BaseException as e:
            outcome[0] = BOX, f"{type(e).__name__}: {e}".encode("utf-8", "replace")

    # The module runs on the stack of the thread that calls it, so it needs one with room to spare.
    threading.stack_size(STACK_BYTES + (16 << 20))
    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    kind, data = outcome[0]
    with open(out, "wb") as f:
        f.write(kind.encode() + b"\0" + data)


# --- serving ---------------------------------------------------------------------

def start(prepared, job):
    """Fork one compile: (its pid, the pipe it will write to)."""
    out, into = os.pipe()
    pid = fork()
    if not pid:
        try:
            null = job["null"]
            os.dup2(null, 0), os.dup2(null, 1)      # the server's own channels to its parent
            compile_and_tell(*prepared, job, into)
        finally:
            os._exit(0)
    os.close(into)
    return pid, out


def stop(running):
    """Kill compiles, and wait until they are gone."""
    for pid, _, _ in running.values():
        os.kill(pid, signal.SIGKILL)
    for pipe, (pid, _, _) in running.items():
        os.waitpid(pid, 0)
        os.close(pipe)
    running.clear()


def outcome_of(pid, data):
    """What a compile that closed its pipe had to say."""
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    kind, _, body = bytes(data).partition(b"\0")
    if code < 0:
        return BOX, f"killed by signal {signal.Signals(-code).name}; this machine may be short of memory".encode()
    if code or not kind:
        return BOX, f"it ended with exit code {code} and no result".encode()
    return kind.decode(), body


def serve(prepared, job, times):
    """Compile `times` times, `workers` at a time, and print each outcome as it comes.

    After the first failure nothing more is started, and what is running is killed.
    """
    running, left = {}, times       # running: pipe -> (pid, deadline, what came through the pipe)
    while left or running:
        while left and len(running) < job["workers"]:
            pid, pipe = start(prepared, job)
            running[pipe] = pid, time.monotonic() + job["seconds"], bytearray()
            left -= 1
        soonest = min(deadline for _, deadline, _ in running.values())
        ready = select.select([0, *running], [], [], max(0, soonest - time.monotonic()))[0]
        if 0 in ready:              # nothing is ever sent during a round, so the parent has gone
            stop(running)
            os._exit(0)
        for pipe in list(running):
            pid, deadline, data = running[pipe]
            if pipe in ready:
                if chunk := os.read(pipe, 1 << 20):
                    data += chunk
                    continue
                kind, body = outcome_of(pid, data)
                os.close(pipe)
                del running[pipe]
            elif time.monotonic() >= deadline:
                kind, body = TIME, b""      # `stop` ends it, with the rest
            else:
                continue
            if kind != OK:
                stop(running)
            print(json.dumps([kind, body.hex() if kind == OK else body.decode("utf-8", "replace")]), flush=True)
            if kind != OK:
                return


def main() -> None:
    job = json.loads(sys.argv[1])
    job["null"] = os.open(os.devnull, os.O_RDWR)       # opened now: the fence refuses it later
    prepared = prepare(job)
    for line in sys.stdin:
        serve(prepared, job, int(line))


if __name__ == "__main__":
    main()
