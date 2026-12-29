"""The sealed box: what it keeps a source from, how compiles in it end, and that nothing replaces it.

As in test_fence.py, every attack is also run where nothing stops it, and must
succeed there. The box and the fence are then tried on their own and together.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import CHIA, FIXTURES, WARP
from staunch import _fence_child, box, build, verify
from staunch.cli import main, parser
from staunch.recipe import load
from staunch.verify import Result
from test_fence import CL23_INCLUDE, NO_LANDLOCK, RAW_READ, WRITE
from test_verify import commit_all, git

pytestmark = pytest.mark.skipif(NO_LANDLOCK is not None or platform.machine() != "x86_64",
                                reason="the sealed box needs x86_64 Linux with Landlock")

K = "((defconstant K {}))\n"
FORMS = pytest.mark.parametrize("cl23", [False, True], ids=["classic", "cl23"])


def including(name="k.clib", *, cl23=False) -> str:
    dialect = "(include *standard-cl-23*) " if cl23 else ""
    return f'(mod (X) {dialect}(include "{name}") (+ X K))\n'


@pytest.fixture
def repo(tmp_path):
    """A project with two include folders. `k.clib` is only in the second: the decoy, K = 2."""
    repo = tmp_path / "repo"
    for name in ("inc1", "inc2", "real"):
        (repo / name).mkdir(parents=True)
    (repo / "inc1" / "README").write_text("git does not record an empty folder\n")
    (repo / "real" / "k.clib").write_text(K.format(1))
    (repo / "inc2" / "k.clib").write_text(K.format(2))
    (repo / "main.clsp").write_text(including())
    return repo


def recipe_file(repo, *, pinned=False, **changes):
    """A recipe for `repo`, kept beside it."""
    commit = {}
    if pinned:
        git(repo, "init", "-q")
        commit = {"commit": commit_all(repo)}
    path = repo.parent / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp", "include": ["inc1", "inc2"],
                                "compiler": f"clvm_tools_rs {box.VERSION}", **commit, **changes}))
    return path


def boxed(repo, **limits) -> bytes:
    """`main.clsp` compiled in the box alone, without the checks `verify` makes first."""
    with box.opened(repo, repo / "main.clsp", [repo / "inc1", repo / "inc2"], **limits) as compile_times:
        return compile_times(1)[0].program


def native(repo, *, fenced=False) -> bytes:
    return build.compile_once(repo / "main.clsp", [repo / "inc1", repo / "inc2"], readable=repo, fenced=fenced)


def run(repo, *flags, command="build", **changes) -> int:
    more = ["--hash", "00" * 32] if command == "verify" else []
    return main([command, str(recipe_file(repo, **changes)), "--root", str(repo), "-n", "1", *more, *flags])


def server_with(monkeypatch, definitions):
    """Replace functions in the server: `definitions` come after its own, before it runs."""
    start = 'if __name__ == "__main__":'
    assert box._CHILD.count(start) == 1
    monkeypatch.setattr(box, "_CHILD", box._CHILD.replace(start, f"{definitions}\n\n{start}"))


NO_FENCE = """
real_load_fence = load_fence
def load_fence(path):
    module = real_load_fence(path)
    module.fence = lambda *args: None
    return module
"""
HOLED = """
def mount(wasi, job):
    wasi.preopen_dir(job["root"], job["guest"], False)
    wasi.preopen_dir("/", "/", True)
"""


# --- hostile sources ---------------------------------------------------------------

ATTACKS = {
    "_read": (RAW_READ, "outside/secret.clib"),
    "cl23 include": (CL23_INCLUDE, "outside/secret.clib"),
    "write a new file": (WRITE, "outside/new"),
    "write over a file": (WRITE, "outside/secret.clib"),
    "write an include file": (WRITE, "repo/inc2/k.clib"),
    "write the source": (WRITE, "repo/main.clsp"),
}


@pytest.mark.parametrize("attack", ATTACKS)
def test_box_and_fence_each_stop_an_attack(repo, monkeypatch, attack):
    text, target = ATTACKS[attack]
    target = repo.parent / target
    (repo.parent / "outside").mkdir()
    (repo.parent / "outside" / "secret.clib").write_text("((defconstant SECRET 4242))\n")
    (repo / "main.clsp").write_text(text.format(path=target))
    before = target.read_bytes() if target.exists() else None

    def got_through(compiled) -> bool:
        """Whether the attack read the secret or changed the file (which is then put back)."""
        try:
            read = (4242).to_bytes(2, "big") in compiled(repo)
        except build.BuildError as e:
            assert not isinstance(e, (box.BoxUnavailable, build.FenceUnavailable)), e
            read = False
        after = target.read_bytes() if target.exists() else None
        if after != before:
            target.unlink() if before is None else target.write_bytes(before)
        return read or after != before

    whole = box._CHILD
    assert got_through(native)                                  # control: neither
    assert not got_through(boxed)                               # both
    server_with(monkeypatch, NO_FENCE)
    assert not got_through(boxed)                               # the box alone
    server_with(monkeypatch, HOLED)
    assert got_through(boxed)                                   # control: a box with a hole, and no fence
    monkeypatch.setattr(box, "_CHILD", whole)
    server_with(monkeypatch, HOLED)
    assert not got_through(boxed)                               # the fence alone


WRITABLE = "def mount(wasi, job):\n    wasi.preopen_dir(job['root'], job['guest'], True)"


@pytest.mark.parametrize("target", ["new", "main.clsp", "inc2/k.clib"])
def test_the_project_is_read_only_inside_the_box(repo, monkeypatch, target):
    """The attacks above name files as the user knows them; this one knows the name used in the box."""
    (repo / "main.clsp").write_text(WRITE.format(path=f"{box.GUEST}/{target}"))
    before = (repo / target).read_bytes() if target != "new" else None
    server_with(monkeypatch, NO_FENCE)
    with pytest.raises(build.BuildError, match="the sealed box refused it"):
        boxed(repo)
    assert ((repo / target).read_bytes() if target != "new" else None) == before
    assert target != "new" or not (repo / target).exists()
    server_with(monkeypatch, WRITABLE)
    assert boxed(repo)                                          # control: a box that can write, and no fence
    assert (repo / target).read_bytes() != before


ESCAPED = """
import errno, socket
def run_module(w, engine, module, job):
    def tried(what):
        try:
            what()
            return "allowed"
        except OSError as e:
            return errno.errorcode[e.errno]
    def attach():
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.ptrace(16, os.getppid(), 0, 0) != 0:        # PTRACE_ATTACH
            raise OSError(ctypes.get_errno(), "")
        libc.ptrace(17, os.getppid(), 0, 0)
    root, outside = job["root"], os.path.dirname(job["root"]) + "/outside.txt"
    return PANIC, json.dumps({
        "read the project": tried(lambda: open(root + "/main.clsp").close()),
        "write the project": tried(lambda: open(root + "/main.clsp", "a").close()),
        "read outside": tried(lambda: open(outside).close()),
        "write outside": tried(lambda: open(outside, "a").close()),
        "write the scratch folder": tried(lambda: open("new", "w").close()),
        "connect": tried(lambda: socket.create_connection(("127.0.0.1", PORT), 5).close()),
        "attach to the server": tried(attach),
    }).encode()
"""


def test_native_code_that_got_out_of_the_box_is_still_fenced(repo, monkeypatch):
    (repo.parent / "outside.txt").write_text("outside")

    def reach() -> dict:
        with pytest.raises(build.BuildError, match="the compiler crashed: ") as error:
            boxed(repo)
        return json.loads(str(error.value).split("the compiler crashed: ")[1])

    with socket.create_server(("127.0.0.1", 0)) as listener:
        server_with(monkeypatch, ESCAPED.replace("PORT", str(listener.getsockname()[1])))
        fenced = reach()
        server_with(monkeypatch, NO_FENCE)
        free = reach()
    assert fenced.pop("read the project") == free.pop("read the project") == "allowed"
    assert fenced.pop("attach to the server") == free.pop("attach to the server") == "EPERM"
    if _fence_child.landlock_abi() < 4:
        del fenced["connect"]       # this kernel's Landlock does not know about TCP
    assert set(fenced.values()) == {"EACCES"}, fenced
    assert set(free.values()) == {"allowed"}, free        # control


# --- files that must not be swapped for others ----------------------------------------

def absolute_link(repo):
    (repo / "inc1" / "k.clib").symlink_to(repo / "real" / "k.clib")


def link_out_and_back(repo):
    (repo / "inc1" / "k.clib").symlink_to(f"../../{repo.name}/real/k.clib")


def link_out(repo):
    (repo.parent / "k.clib").write_text(K.format(1))
    (repo / "inc1" / "k.clib").symlink_to("../../k.clib")


def absolute_link_to_a_folder(repo):
    shutil.rmtree(repo / "inc1")
    (repo / "inc1").symlink_to(repo / "real")


@FORMS
@pytest.mark.parametrize("link", [absolute_link, link_out_and_back, link_out, absolute_link_to_a_folder])
def test_a_link_the_box_does_not_follow_stops_the_compile(repo, link, cl23):
    (repo / "main.clsp").write_text(including(cl23=cl23))
    decoy = native(repo)
    assert boxed(repo) == decoy         # control: without the link, the second folder's file is used
    link(repo)
    assert native(repo) != decoy        # control: the link leads to another program
    with pytest.raises(build.BuildError, match="the sealed box refused it .*A symlink must be relative") as error:
        boxed(repo)
    assert str(repo / "inc1" / "k.clib") in str(error.value) and box.GUEST not in str(error.value)


@FORMS
def test_a_name_that_climbs_out_stops_the_compile(repo, cl23):
    (repo / "main.clsp").write_text(including("../../k.clib", cl23=cl23))
    deep = repo / "deep" / "er" / "inc2"
    deep.mkdir(parents=True)
    (repo / "deep" / "k.clib").write_text(K.format(2))        # the decoy, for the second folder
    (repo.parent / "k.clib").write_text(K.format(1))          # the right one, beside the project
    with box.opened(repo, repo / "main.clsp", [deep]) as compile_times:
        assert compile_times(1)                               # control: the decoy can be reached
    with pytest.raises(build.BuildError, match="the sealed box refused it"):
        with box.opened(repo, repo / "main.clsp", [repo / "inc1", deep]) as compile_times:
            compile_times(1)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
@FORMS
def test_an_unreadable_file_stops_the_compile(repo, cl23):
    (repo / "main.clsp").write_text(including(cl23=cl23))
    decoy = native(repo)
    (repo / "inc1" / "k.clib").write_text(K.format(1))
    right = boxed(repo)
    assert right != decoy
    (repo / "inc1" / "k.clib").chmod(0)
    assert native(repo) == decoy        # control: this is the swap, and the native compiler makes it
    with pytest.raises(build.BuildError, match="the sealed box refused it .*inc1/k.clib"):
        boxed(repo)


@FORMS
def test_a_file_too_large_for_the_memory_limit_stops_the_compile(repo, cl23):
    (repo / "main.clsp").write_text(including(cl23=cl23))
    decoy = boxed(repo, memory=32)
    (repo / "inc1" / "k.clib").write_text("(\n" + ("; " + "x" * 97 + "\n") * 200_000 + "(defconstant K 1))\n")
    with pytest.raises(build.BuildError, match="memory limit of 32 MB.*--compile-memory"):
        boxed(repo, memory=32)
    assert boxed(repo) != decoy         # control: with more memory it is read, and is another program


@FORMS
def test_a_relative_link_inside_the_project_is_followed(repo, cl23):
    (repo / "main.clsp").write_text(including(cl23=cl23))
    decoy = boxed(repo)
    (repo / "inc1" / "k.clib").symlink_to("../real/k.clib")
    assert boxed(repo) == native(repo) != decoy


def test_what_the_text_scan_refuses_is_refused_for_the_box_too(repo, capsys):
    (repo / "main.clsp").write_text(including("../real/k.clib"))
    assert run(repo, include=["inc1"]) == 2
    said = capsys.readouterr().err
    assert "in a sealed build every file must be named by a plain path" in said and "fenced compile" not in said
    (repo / "main.clsp").write_text(including())
    link_out(repo)
    assert run(repo) == 2
    assert "a sealed compile cannot follow it" in capsys.readouterr().err


# --- the same programs as the native compiler --------------------------------------------

@pytest.mark.parametrize("path", sorted([*CHIA.glob("*.recipe.json"), *WARP.glob("*.recipe.json")]),
                         ids=lambda path: path.name.split(".")[0])
def test_the_box_gives_the_same_bytes_as_the_native_compiler(path):
    recipe = load(path)
    sealed, other = verify.rebuild(recipe, 1), verify.rebuild(recipe, 1, sealed=False)
    assert sealed.sealed and not other.sealed
    assert [v.program for v in sealed.variants] == [v.program for v in other.variants]


def test_every_program_of_an_unstable_source_still_appears():
    """As in test_unstable.py: the chance to miss the rare one 512 times is under 1 in 10**11."""
    recipe = load(FIXTURES / "unstable" / "two_way.recipe.json")
    rare = bytes.fromhex("9bde1c11c9705aba87d23b50e0b4770295a1f16b62df2229bac7ee48f109a6cd")
    report = verify.verify_hash(recipe, rare, most=512)
    assert report.build.sealed and report.result == Result.CODE_MATCH
    assert len(report.build.variants) == 2 and report.build.mod_hashes[report.variant] == rare


def test_a_source_that_builds_its_own_path_in_gives_the_same_program_everywhere(repo, tmp_path):
    (repo / "main.clsp").write_text("(mod () (defconst K (_get_compile_filename)) K)\n")
    first = boxed(repo)
    assert f"{box.GUEST}/main.clsp".encode() in first
    moved = repo.rename(tmp_path / "elsewhere")
    assert boxed(moved) == first


# --- how a compile can end ------------------------------------------------------------------

def nested(depth):
    return "(mod () (q . " + "(" * depth + "1" + ")" * depth + "))"


ENDS = {
    "compile error": ("(mod (X) X\n", [], "compile failed for .*missing \\)"),
    "missing file": (including("none.clib"), [], "compile failed for .*none.clib"),
    "memory": ("(mod () (include *standard-cl-23*) (defmac m () (m)) (m))\n", ["--compile-memory", "64"],
               "stopped at the memory limit of 64 MB.*--compile-memory MB raises"),
    "stack": (nested(300_000), [], "ran out of stack"),
    "refused": (WRITE.format(path=f"{box.GUEST}/inc1/new"), [], "the sealed box refused it .*/repo/inc1/new"),
    # Grows without end, and would reach any time limit this short before the memory limit.
    "time": ("(mod () (defconst K (a (com (q . (a (q 2 2 (c 2 ())) (c (q 2 2 (c 2 ())) ())))) ())) K)\n",
             ["--compile-timeout", "0.5"], "time limit of 0.5 seconds.*--compile-timeout SECONDS raises"),
}


@pytest.mark.parametrize("command", ["build", "verify"])
@pytest.mark.parametrize("end", ENDS)
def test_every_stop_has_its_own_message_and_exits_2(repo, capsys, end, command):
    text, flags, message = ENDS[end]
    (repo / "main.clsp").write_text(text)
    assert run(repo, *flags, command=command) == 2
    out, err = capsys.readouterr()
    [refusal] = [line for line in err.splitlines() if line.startswith("Refused: ")]
    assert out == "" and "no match" not in err.lower()
    assert re.search(message, refusal), refusal
    assert str(repo / "main.clsp") in refusal
    assert ("compile failed" in refusal) == (end in ("compile error", "missing file"))
    assert box.GUEST not in err


def use_module(monkeypatch, tmp_path, body):
    """Put another module in the box: `body` is its text, after the imports every one of them has."""
    make = "import os, sys, wasmtime\nopen(sys.argv[1], 'wb').write(wasmtime.wat2wasm(sys.argv[2]))\nos._exit(0)"
    text = ('(module (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))'
            '(import "wasi_snapshot_preview1" "fd_write" (func $write (param i32 i32 i32 i32) (result i32)))'
            '(import "box" "result" (func $result (param i32 i32))) (memory (export "memory") 1)'
            '(data (i32.const 8) "ff01") (data (i32.const 16) "\\08\\00\\00\\00\\04\\00\\00\\00")' + body + ")")
    path = tmp_path / "other.wasm"
    subprocess.run([sys.executable, "-c", make, str(path), text], check=True)
    monkeypatch.setattr(box, "MODULE", path)
    monkeypatch.setattr(box, "MODULE_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    return path


GIVE = "(call $result (i32.const 8) (i32.const 4))"
PRINT = "(drop (call $write (i32.const 1) (i32.const 16) (i32.const 1) (i32.const 64)))"
START = '(func (export "_start") {})'


@pytest.mark.parametrize("body, kind, message", [
    (START.format(GIVE + "(call $exit (i32.const 4))"), build.BuildError, "compile failed for .*the compiler crashed"),
    (START.format(GIVE + "(call $exit (i32.const 3))"), build.BuildError, "compile failed for"),
    (START.format(GIVE + "(call $exit (i32.const 5))"), build.BuildError, "memory limit"),
    (START.format(GIVE + "(call $exit (i32.const 9))"), box.BoxUnavailable, "exit code 9"),
    (START.format("unreachable"), box.BoxUnavailable, "unreachable"),
    (START.format("(drop (i32.load (i32.const -4)))"), build.BuildError, "ran out of stack"),
    ('(func $f (export "_start") (call $f))', build.BuildError, "ran out of stack"),
    (START.format(PRINT + "(call $exit (i32.const 0))"), box.BoxUnavailable, "without handing over one program"),
    (START.format(GIVE + GIVE), box.BoxUnavailable, "without handing over one program"),
    (START.format("(loop $l (br $l))"), build.BuildError, "time limit"),
], ids=["panic", "error after a program", "memory", "unknown code", "a trap", "out of bounds", "endless recursion",
        "only printed", "two programs", "endless loop"])
def test_how_the_module_ends_decides_what_is_said(repo, monkeypatch, tmp_path, body, kind, message):
    use_module(monkeypatch, tmp_path, body)
    with pytest.raises(build.BuildError, match=message) as error:
        boxed(repo, timeout=2)
    assert type(error.value) is kind


def test_control_a_module_that_hands_over_one_program(repo, monkeypatch, tmp_path):
    use_module(monkeypatch, tmp_path, START.format(PRINT + GIVE))
    assert boxed(repo) == b"ff01"


@pytest.mark.parametrize("then, message", [
    ("os.kill(os.getpid(), signal.SIGKILL)", "killed by signal SIGKILL; this machine may be short of memory"),
    ("os._exit(7)", "exit code 7 and no result"),
    ("raise RuntimeError('odd')", "RuntimeError: odd"),
    ("os.kill(os.getppid(), signal.SIGKILL), time.sleep(60)", "its server ended with exit code -9"),
], ids=["killed", "exits", "raises", "takes the server along"])
def test_a_box_that_breaks_down_says_nothing_about_the_source(repo, monkeypatch, then, message):
    server_with(monkeypatch, f"def run_module(*args):\n    {then}")
    with pytest.raises(box.BoxUnavailable, match=f"{message}.*says nothing about the source.*--fence-only"):
        boxed(repo)


def test_a_pinned_build_names_the_users_files(repo):
    (repo / "main.clsp").write_text(including("none.clib"))
    with pytest.raises(build.BuildError) as error:
        verify.rebuild(load(recipe_file(repo, pinned=True), root=repo), 1)
    said = str(error.value)
    assert f"compile failed for {repo / 'main.clsp'}" in said and "staunch-" not in said


def test_an_enormous_time_limit_is_accepted(repo):
    assert boxed(repo, timeout=1e300)


# --- where the box cannot run ------------------------------------------------------------------

WITHOUT_WASMTIME = """
class Missing:
    def find_spec(name, path=None, target=None):
        if name == "wasmtime":
            raise ModuleNotFoundError("No module named 'wasmtime'")
sys.meta_path.insert(0, Missing)
"""
WITHOUT_LANDLOCK = NO_FENCE.replace("module.fence = lambda *args: None",
                                    "def none():\n        raise module.FenceError('no Landlock here')\n"
                                    "    module.landlock_abi = none")
IDLE_FENCE = NO_FENCE.replace("module.fence = lambda *args: None", "module.restrict = lambda read, write: 1")
THREAD = NO_FENCE.replace("module.fence = lambda *args: None",
                          "threading.Thread(target=time.sleep, args=(60,), daemon=True).start()")
NO_NEW_CODE = "prctl(65, 1)"       # PR_SET_MDWE: from now on, no memory can be made executable


def changed_module(monkeypatch, tmp_path):
    blob = bytearray(box.MODULE.read_bytes())
    blob[-1] ^= 1
    (tmp_path / "changed.wasm").write_bytes(blob)
    monkeypatch.setattr(box, "MODULE", tmp_path / "changed.wasm")


REASONS = {
    "no wasmtime": (lambda m, t: server_with(m, WITHOUT_WASMTIME), "wasmtime is not installed", "--fence-only"),
    "no executable memory": (lambda m, t: server_with(m, NO_NEW_CODE), "into machine code", "--fence-only"),
    "ARM": (lambda m, t: m.setattr(platform, "machine", lambda: "aarch64"), "x86_64 Linux only", "--fence-only"),
    "changed module": (changed_module, "not the compiler module this version", "--fence-only"),
    "missing module": (lambda m, t: m.setattr(box, "MODULE", t / "none.wasm"), "none.wasm", "--fence-only"),
    "no Landlock": (lambda m, t: server_with(m, WITHOUT_LANDLOCK), "no Landlock here", "--unfenced"),
    "a fence that does nothing": (lambda m, t: server_with(m, IDLE_FENCE), "was not refused", "--unfenced"),
    "a thread before the fence": (lambda m, t: server_with(m, THREAD), "a thread was already running", "--unfenced"),
}


@pytest.mark.parametrize("command", ["build", "verify"])
@pytest.mark.parametrize("reason", REASONS)
def test_a_box_that_cannot_run_is_a_refusal_and_nothing_else_compiles(repo, monkeypatch, tmp_path, capsys, reason,
                                                                      command):
    breaks, message, way_out = REASONS[reason]
    if reason == "no executable memory" and not can_forbid_new_code():
        pytest.skip("this kernel has no PR_SET_MDWE")
    natively = []
    real = build.compile_once
    monkeypatch.setattr(build, "compile_once", lambda *a, **k: natively.append(1) or real(*a, **k))
    breaks(monkeypatch, tmp_path)
    assert run(repo, command=command) == 2
    out, err = capsys.readouterr()
    assert out == "" and "Refused: " in err and message in err and way_out in err
    assert "no match" not in err.lower() and natively == []
    if command == "build":
        assert run(repo, "--fence-only") == 0       # control: only when asked
        assert natively == [1]


def can_forbid_new_code() -> bool:
    code = "import ctypes, sys\nsys.exit(ctypes.CDLL(None).prctl(65, 1, 0, 0, 0) != 0)"
    return subprocess.run([sys.executable, "-c", code]).returncode == 0


# --- which compiler is used -----------------------------------------------------------------

@pytest.fixture
def used(monkeypatch):
    """Which way each round went: "box", "fenced" or "unfenced"."""
    ways, real_open, real_many = [], box.opened, build.compile_many
    monkeypatch.setattr(box, "opened", lambda *a, **k: ways.append("box") or real_open(*a, **k))
    monkeypatch.setattr(build, "compile_many", lambda *a, **k: ways.append("fenced" if k["fenced"] else "unfenced")
                        or real_many(*a, **k))
    return ways


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize("flags, way", [([], "box"), (["--fence-only"], "fenced"), (["--unfenced"], "unfenced")],
                         ids=["default", "fence-only", "unfenced"])
def test_the_option_decides(repo, used, flags, way, pinned):
    assert run(repo, *flags, pinned=pinned) == 0
    assert used == [way]


def test_an_older_version_uses_the_installed_compiler(repo, used, monkeypatch):
    monkeypatch.setattr(build, "compiler_version", lambda: "0.1.48")
    assert run(repo, compiler="clvm_tools_rs 0.1.48") == 0
    assert used == ["fenced"]


def test_the_installed_version_matters_only_when_it_is_used(repo, monkeypatch, capsys):
    monkeypatch.setattr(build, "compiler_version", lambda: "0.1.48")
    assert run(repo) == 0
    for flag in ("--fence-only", "--unfenced"):
        assert run(repo, flag) == 2
        assert "needs clvm_tools_rs 0.4.0; this machine has 0.1.48" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["build"], ["verify", "--hash", "00" * 32]], ids=["build", "verify"])
def test_the_two_native_options_exclude_each_other(command, capsys):
    with pytest.raises(SystemExit) as stop:
        main([command[0], "r.json", *command[1:], "--fence-only", "--unfenced"])
    assert stop.value.code == 2 and "not allowed with" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["0", "-1", "31", "4097", "1.5", "much", ""])
def test_a_bad_memory_limit_is_refused(capsys, value):
    with pytest.raises(SystemExit) as stop:
        main(["build", "r.json", f"--compile-memory={value}"])
    assert stop.value.code == 2
    assert "--compile-memory: must be a whole number of megabytes from 32 to 4096" in capsys.readouterr().err


@pytest.mark.parametrize("flags, memory", [([], 1024), (["--compile-memory", "32"], 32),
                                           (["--compile-memory", "4096"], 4096)])
def test_the_memory_limit_reaches_the_box(repo, monkeypatch, flags, memory):
    given, real = [], box.opened
    monkeypatch.setattr(box, "opened", lambda *a, **k: given.append(k["memory"]) or real(*a, **k))
    assert parser().parse_args(["build", "r.json", *flags]).compile_memory == memory
    assert run(repo, *flags) == 0
    assert given == [memory]


@pytest.mark.parametrize("flags, sealed, fenced, line", [
    ([], True, True, "  Box: on, clvm_tools_rs 0.4.0 ran inside a WebAssembly sandbox\n"),
    (["--fence-only"], False, True, "  Box: off, the installed native compiler was used\n"),
    (["--unfenced"], False, False, "  Box: off, the installed native compiler was used\n"),
], ids=["default", "fence-only", "unfenced"])
def test_the_report_says_which_way_it_was(repo, capsys, flags, sealed, fenced, line):
    assert run(repo, *flags, command="verify") == 1
    out = capsys.readouterr().out
    assert line in out and ("  Fence: on" in out) == fenced
    assert run(repo, *flags, "--json", command="verify") == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["sealed"], report["fenced"]) == (sealed, fenced)


# --- the server and its processes ---------------------------------------------------------------

def processes(folder) -> list[int]:
    """The servers and compiles at work for a project under `folder`: its path is in their arguments."""
    found = []
    for entry in Path("/proc").iterdir():
        try:
            if entry.name.isdigit() and f'"root": "{folder}' in (entry / "cmdline").read_text(errors="replace"):
                found.append(int(entry.name))
        except OSError:
            pass            # it ended while we looked
    return found


def wait_for(condition, seconds=20):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
def test_one_server_does_every_round(repo, monkeypatch, pinned):
    servers, rounds = [], []
    real_popen, real_round = subprocess.Popen, box._compile_many

    def popen(command, **kwargs):
        if box._CHILD in command:
            servers.append(json.loads(command[-1])["root"])
        return real_popen(command, **kwargs)

    monkeypatch.setattr(box.subprocess, "Popen", popen)
    monkeypatch.setattr(box, "_compile_many", lambda *a: rounds.append(a[-1]) or real_round(*a))
    report = verify.verify_hash(load(recipe_file(repo, pinned=pinned), root=repo), bytes(32), 16, most=40)
    assert report.result == Result.NO_MATCH and report.build.compiles == 40 and rounds == [16, 16, 8]
    assert len(servers) == 1
    assert (servers[0] == str(repo)) != pinned          # a pinned build's server holds the export
    assert processes(repo.parent) == [] and not Path(servers[0]).exists() == pinned


def test_a_server_goes_on_after_a_failed_round(repo):
    with box.opened(repo, repo / "main.clsp", [repo / "inc1", repo / "inc2"]) as compile_times:
        [before] = compile_times(2)
        (repo / "main.clsp").write_text("(mod (X) X\n")
        with pytest.raises(build.BuildError, match="compile failed"):
            compile_times(9)
        (repo / "main.clsp").write_text(including())
        assert compile_times(2) == [before]


def test_no_compiles_is_an_error(repo):
    with pytest.raises(ValueError, match="at least once"), box.opened(repo, repo / "main.clsp", []) as compile_times:
        compile_times(0)


# The first compile fails once the others are at work; the others would run for a minute.
FIRST_FAILS = """
started = 0
real_start = start
def start(prepared, job):
    global started
    started += 1
    print(started, file=sys.stderr, flush=True)
    return real_start(prepared, job)
def run_module(w, engine, module, job):
    time.sleep(1 if started == 1 else 60)
    return COMPILE_ERROR, b"the first one"
"""


def test_the_first_failure_stops_the_rest(repo, monkeypatch):
    monkeypatch.setattr(build, "workers", lambda: 3)
    server_with(monkeypatch, FIRST_FAILS)
    said, real = [], box._compile_many

    def compile_many(server, errors, *args):
        try:
            return real(server, errors, *args)
        finally:
            said.append((errors.read_text().split(), processes(repo)))

    monkeypatch.setattr(box, "_compile_many", compile_many)
    began = time.monotonic()
    with pytest.raises(build.BuildError, match="the first one"):
        with box.opened(repo, repo / "main.clsp", []) as compile_times:
            compile_times(10)
    assert time.monotonic() - began < 30
    [(started, left)] = said
    assert started == ["1", "2", "3"]       # none of the seven that were waiting
    assert len(left) == 1                   # only the server
    assert processes(repo) == []


@pytest.mark.parametrize("text, limits", [(including(), {}), ("(mod (X) X\n", {}), (ENDS["time"][0], {"timeout": 0.5}),
                                          (ENDS["memory"][0], {"memory": 64})],
                         ids=["success", "compile error", "timeout", "memory"])
def test_no_process_is_left_behind(repo, text, limits):
    (repo / "main.clsp").write_text(text)
    with box.opened(repo, repo / "main.clsp", [repo / "inc2"], **limits) as compile_times:
        assert len(processes(repo)) >= 1        # control: they can be seen
        try:
            compile_times(4)
        except build.BuildError:
            assert text != including()
    assert processes(repo) == []


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGINT])
def test_a_killed_staunch_leaves_no_process_behind(repo, monkeypatch, tmp_path, how):
    module = use_module(monkeypatch, tmp_path, START.format("(loop $l (br $l))"))
    # A shell may have started us with SIGINT ignored, which would be passed on.
    code = ("import signal, sys\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "from pathlib import Path\nfrom staunch import box, build, cli\n"
            f"box.MODULE, box.MODULE_SHA256 = Path({str(module)!r}), {box.MODULE_SHA256!r}\n"
            "build.workers = lambda: 2\ncli.main(sys.argv[1:])\n")
    # Killed outright, it leaves its scratch folder: hence TMPDIR.
    staunch = subprocess.Popen([sys.executable, "-c", code, "build", str(recipe_file(repo)), "--root", str(repo)],
                               cwd=Path(box.__file__).parents[1], stderr=subprocess.DEVNULL,
                               env={**os.environ, "TMPDIR": str(tmp_path)})
    try:
        wait_for(lambda: len(processes(repo)) == 3)         # the server and two compiles
        staunch.send_signal(how)
        staunch.wait(20)
    finally:
        staunch.kill()
        staunch.wait()
    wait_for(lambda: not processes(repo), 10)


def test_a_killed_server_leaves_no_process_behind(repo, monkeypatch):
    monkeypatch.setattr(build, "workers", lambda: 2)
    server_with(monkeypatch, "def run_module(*args):\n    time.sleep(60)")
    popen, servers = subprocess.Popen, []
    monkeypatch.setattr(box.subprocess, "Popen", lambda *a, **k: servers.append(popen(*a, **k)) or servers[-1])
    with box.opened(repo, repo / "main.clsp", []) as compile_times:
        servers[0].stdin.write("2\n")
        servers[0].stdin.flush()
        wait_for(lambda: len(processes(repo)) == 3)
        servers[0].kill()
        with pytest.raises(box.BoxUnavailable, match="exit code -9"):
            compile_times(1)
        wait_for(lambda: not processes(repo), 10)


def test_other_processes_cannot_look_inside_the_box(repo, monkeypatch):
    monkeypatch.setattr(build, "workers", lambda: 2)
    server_with(monkeypatch, "def run_module(*args):\n    time.sleep(3)\n    return OK, b'\\x01'")
    popen, servers = subprocess.Popen, []
    monkeypatch.setattr(box.subprocess, "Popen", lambda *a, **k: servers.append(popen(*a, **k)) or servers[-1])
    with box.opened(repo, repo / "main.clsp", []) as compile_times:
        servers[0].stdin.write("2\n")
        servers[0].stdin.flush()
        wait_for(lambda: len(processes(repo)) == 3)
        for pid in processes(repo):
            with pytest.raises(PermissionError):
                Path(f"/proc/{pid}/environ").read_bytes()
        ordinary = popen(["sleep", "60"])
        # Control. It is empty for a moment, while the program is still being started.
        wait_for(lambda: Path(f"/proc/{ordinary.pid}/environ").read_bytes())
        ordinary.kill()
        ordinary.wait()
