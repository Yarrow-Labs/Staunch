"""The time limit on each compile, tried with a child that only sleeps or fails."""
import json
import os

import pytest

from conftest import CHIA, MAINNET
from staunch import build, verify
from staunch.cli import main, parser
from staunch.recipe import load
from test_verify import commit_all, git

pytestmark = pytest.mark.usefixtures("native")     # test_box.py has the box's own tests
LIMIT = 1       # seconds: enough for the child to start and write its pid
SLEEP = "time.sleep(60)"


@pytest.fixture
def child(tmp_path, monkeypatch):
    """Swap the compiler for a child that records its pid, then runs `then`. Returns the pids so far."""
    log = tmp_path / "pids"

    def use(then=SLEEP):
        monkeypatch.setattr(build, "_CHILD", "import os, sys, time\n"
                            f"with open({str(log)!r}, 'a') as f:\n    f.write(f'{{os.getpid()}}\\n')\n{then}\n")
        return lambda: [int(line) for line in log.read_text().split()]
    return use


def recipe_file(tmp_path, *, pinned=False):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.clsp").write_text("(mod (X) X)\n")
    commit = {}
    if pinned:
        git(repo, "init", "-q")
        commit = {"commit": commit_all(repo)}
    path = repo / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp",
                                "compiler": f"clvm_tools_rs {build.compiler_version()}", **commit}))
    return path


def assert_gone(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)         # signal 0 only asks whether the process exists


def test_a_slow_compile_is_stopped_and_its_process_is_gone(tmp_path, child):
    pids = child()
    source = tmp_path / "main.clsp"
    with pytest.raises(build.BuildError) as error:
        build.compile_once(source, [], timeout=LIMIT)
    said = str(error.value)
    assert str(source) in said and f"limit of {LIMIT} seconds" in said and "--compile-timeout" in said
    assert "six minutes" in said
    [pid] = pids()
    assert_gone(pid)


@pytest.mark.parametrize("command", [["build"], ["verify", "--hash", "00" * 32]], ids=["build", "verify"])
def test_a_timeout_exits_2(tmp_path, child, capsys, command):
    pids = child()
    path = recipe_file(tmp_path)
    assert main([command[0], str(path), *command[1:], "-n", "1", "--compile-timeout", str(LIMIT)]) == 2
    said = capsys.readouterr().err
    assert said.startswith("Refused: ") and str(path.parent / "main.clsp") in said
    assert f"limit of {LIMIT} seconds" in said and "--compile-timeout" in said
    assert_gone(pids()[0])


def test_a_pinned_build_names_the_users_file(tmp_path, child):
    child()
    path = recipe_file(tmp_path, pinned=True)
    with pytest.raises(build.BuildError) as error:
        verify.rebuild(load(path), 1, timeout=LIMIT)
    assert f"the compile of {path.parent / 'main.clsp'} was stopped" in str(error.value)


@pytest.mark.parametrize("then, limit, kind, match", [
    (SLEEP, LIMIT, build.BuildError, "time limit"),
    ("sys.exit(3)", 60, build.BuildError, "exited with code 3"),
    ("sys.exit(4)", 60, build.FenceUnavailable, "could not be fenced"),
], ids=["timeout", "compile error", "no fence"])
@pytest.mark.parametrize("workers", [1, 2])
def test_queued_compiles_do_not_start_after_a_failure(tmp_path, child, monkeypatch, workers, then, limit, kind, match):
    pids = child(then)
    monkeypatch.setattr(os, "cpu_count", lambda: workers)
    with pytest.raises(kind, match=match) as error:
        build.compile_many(tmp_path / "main.clsp", [], 10, timeout=limit)
    assert type(error.value) is kind
    assert 1 <= len(pids()) <= workers
    for pid in pids():
        assert_gone(pid)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "soon", ""])
def test_a_bad_limit_is_refused(capsys, value):
    with pytest.raises(SystemExit) as stop:
        main(["build", "recipe.json", f"--compile-timeout={value}"])
    assert stop.value.code == 2
    assert "--compile-timeout: must be a number of seconds above 0" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["build"], ["verify", "--hash", "00" * 32]], ids=["build", "verify"])
def test_the_default_limit(command):
    assert parser().parse_args([command[0], "r.json", *command[1:]]).compile_timeout == build.COMPILE_SECONDS == 600


@pytest.mark.parametrize("command", [["build"], ["verify", "--hash", "00" * 32],
                                     ["verify", "--puzzle-file"]], ids=["build", "hash", "puzzle"])
@pytest.mark.parametrize("flag, limit", [([], 600), (["--compile-timeout", "90.5"], 90.5)], ids=["default", "given"])
def test_the_limit_reaches_every_compile(tmp_path, monkeypatch, command, flag, limit):
    if command[-1] == "--puzzle-file":
        puzzle = tmp_path / "puzzle.hex"
        puzzle.write_text(json.loads((MAINNET / "cat_std.json").read_text())["puzzle_reveal"])
        command = [*command, str(puzzle)]
    limits = []

    def stub(*args, **kwargs):          # the program `1`, without the cost of compiling
        limits.append(kwargs["timeout"])
        return b"\x01"

    monkeypatch.setattr(build, "compile_once", stub)
    main([command[0], str(CHIA / "cat_v2.recipe.json"), *command[1:], "-n", "2", *flag])
    assert limits == [limit, limit]


@pytest.mark.parametrize("limit", [600, 1e300], ids=["default", "enormous"])
def test_an_ordinary_compile_is_unaffected(capsys, limit):
    assert main(["build", str(CHIA / "cat_v2.recipe.json"), "-n", "1", "--compile-timeout", str(limit)]) == 0
    assert capsys.readouterr().out.startswith("37bef360ee858133b69d595a906dc45d01af50379dad515eb9518abb7c1d2a7a")
