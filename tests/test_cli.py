"""The command line, including --coin against a stand-in for `chia rpc`."""
import json
import stat
import subprocess
import sys

import pytest

from conftest import CHIA, MAINNET, TIMES, write_recipe
from staunch import cli, program
from staunch.cli import main
from test_fence import child_with, needs_landlock
from test_verify import commit_all, git, skip_inside_git


def fixture(name):
    return json.loads((MAINNET / f"{name}.json").read_text())


def fake_chia(tmp_path, fx, spent=True):
    """A `chia` command that answers the two RPCs from a mainnet fixture."""
    coin = fx["coin"]
    record = {"coin": coin, "spent_block_index": fx["height"] if spent else 0}
    script = tmp_path / "chia"
    script.write_text(f"""#!{sys.executable}
import json, sys
cmd = sys.argv[3]
if cmd == "get_coin_record_by_name":
    print(json.dumps({{"success": True, "coin_record": {json.dumps(record)}}}))
elif cmd == "get_puzzle_and_solution":
    print(json.dumps({{"success": True, "coin_solution": {{"puzzle_reveal": {json.dumps(fx["puzzle_reveal"])}}}}}))
else:
    sys.exit(1)
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_build_prints_the_mod_hash(capsys):
    assert main(["build", str(CHIA / "cat_v2.recipe.json"), "-n", str(TIMES)]) == 0
    assert capsys.readouterr().out.startswith("37bef360ee858133b69d595a906dc45d01af50379dad515eb9518abb7c1d2a7a")


def test_verify_a_spent_coin_through_the_node(tmp_path, capsys):
    chia = fake_chia(tmp_path, fixture("cat_std"))
    code = main(["verify", str(CHIA / "cat_v2.recipe.json"), "--coin", "ab" * 32, "--chia", chia,
                 "-n", str(TIMES), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["result"] == "code-match" and out["found_at"] == "the whole puzzle"


def test_an_unspent_coin_falls_back_to_its_hash(tmp_path, capsys):
    chia = fake_chia(tmp_path, fixture("std"), spent=False)
    code = main(["verify", str(CHIA / "standard_wallet.recipe.json"), "--coin", "ab" * 32, "--chia", chia,
                 "-n", str(TIMES)])
    out = capsys.readouterr().out
    assert code == 1 and "unspent" in out


def test_control_a_node_whose_reveal_does_not_hash_to_the_coin(tmp_path, capsys):
    fx = fixture("cat_std")
    fx["coin"]["puzzle_hash"] = "0x" + program.tree_hash(program.from_hex(fixture("std")["puzzle_reveal"])).hex()
    chia = fake_chia(tmp_path, fx)
    assert main(["verify", str(CHIA / "cat_v2.recipe.json"), "--coin", "ab" * 32, "--chia", chia]) == 2
    assert "does not hash" in capsys.readouterr().err


def test_no_match_exits_1(capsys):
    reveal = json.loads((MAINNET / "std.json").read_text())["puzzle_reveal"]
    assert main(["verify", str(CHIA / "cat_v2.recipe.json"), "--puzzle", reveal, "-n", str(TIMES)]) == 1
    assert capsys.readouterr().out.startswith("NO MATCH")


def test_a_refusal_exits_2(tmp_path, capsys):
    bad = tmp_path / "r.json"
    bad.write_text(json.dumps({"staunch": 1, "source": "missing.clsp", "compiler": "clvm_tools_rs 0.4.0"}))
    assert main(["verify", str(bad), "--hash", "00" * 32]) == 2
    assert "not found" in capsys.readouterr().err


def test_a_puzzle_hash_of_the_wrong_length_is_refused(capsys):
    assert main(["verify", str(CHIA / "cat_v2.recipe.json"), "--hash", "ab" * 31]) == 2
    assert "32 bytes" in capsys.readouterr().err


def test_the_human_report_reads_clearly(capsys):
    reveal = json.loads((MAINNET / "cat_std.json").read_text())["puzzle_reveal"]
    assert main(["verify", str(CHIA / "cat_v2.recipe.json"), "--puzzle", reveal, "-n", str(TIMES)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("MATCH (code only): Chia CAT v2")
    assert "Code found in: the whole puzzle" in out
    assert "Build: 4 compiles, one program (stable)" in out


def test_control_a_puzzle_over_the_limit_is_refused_and_the_limit_can_be_raised(capsys):
    reveal = json.loads((MAINNET / "std.json").read_text())["puzzle_reveal"]
    size = len(bytes.fromhex(reveal.removeprefix("0x")))
    recipe = str(CHIA / "standard_wallet.recipe.json")
    assert main(["verify", recipe, "--puzzle", reveal, "--max-puzzle-bytes", str(size - 1)]) == 2
    assert "the limit is" in capsys.readouterr().err
    assert main(["verify", recipe, "--puzzle", reveal, "--max-puzzle-bytes", str(size), "-n", str(TIMES)]) in (0, 1)
    assert "Refused" not in capsys.readouterr().err


def test_control_a_node_reveal_over_the_limit_is_refused(tmp_path, capsys):
    chia = fake_chia(tmp_path, fixture("cat_std"))
    assert main(["verify", str(CHIA / "cat_v2.recipe.json"), "--coin", "ab" * 32, "--chia", chia,
                 "--max-puzzle-bytes", "100"]) == 2
    assert "the limit is" in capsys.readouterr().err


def node_replying(tmp_path, record, spend=""):
    """A `chia` command that prints the given text for each of the two RPCs."""
    script = tmp_path / "chia"
    script.write_text(f"""#!{sys.executable}
import sys
print({record!r} if sys.argv[3] == "get_coin_record_by_name" else {spend!r})
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def verify_coin(chia):
    return main(["verify", str(CHIA / "standard_wallet.recipe.json"), "--coin", "ab" * 32, "--chia", chia,
                 "-n", str(TIMES)])


def record_reply(**fields):
    return json.dumps({"success": True, **fields})


SPENT = record_reply(coin_record={"coin": {"puzzle_hash": "0x" + "00" * 32}, "spent_block_index": 1})


@pytest.mark.parametrize("record, wrong", [
    (record_reply(), "`coin_record` is missing"),
    (record_reply(coin_record=None), "`coin_record` is missing"),
    (record_reply(coin_record={"coin": {}}), "`puzzle_hash` is missing"),
    (record_reply(coin_record={"coin": {"puzzle_hash": "zz"}}), "`puzzle_hash` is missing or not a hex"),
    (record_reply(coin_record={"coin": {"puzzle_hash": 5}}), "`puzzle_hash` is missing or not a hex"),
    (record_reply(coin_record={"coin": {"puzzle_hash": "00" * 31}}), "`puzzle_hash` is 31 bytes"),
    ("[]", "not a JSON object"),
    ("starting up", "not JSON: 'starting up"),
])
def test_a_bad_coin_record_reply_is_refused(tmp_path, capsys, record, wrong):
    assert verify_coin(node_replying(tmp_path, record)) == 2
    err = capsys.readouterr().err
    assert err.startswith("Refused: chia rpc get_coin_record_by_name") and wrong in err


@pytest.mark.parametrize("spend, wrong", [
    (record_reply(), "`coin_solution` is missing"),
    (record_reply(coin_solution={}), "`puzzle_reveal` is missing"),
    (record_reply(coin_solution={"puzzle_reveal": "zz"}), "`puzzle_reveal` is missing or not a hex"),
    (record_reply(coin_solution={"puzzle_reveal": 5}), "`puzzle_reveal` is missing or not a hex"),
])
def test_a_bad_puzzle_and_solution_reply_is_refused(tmp_path, capsys, spend, wrong):
    assert verify_coin(node_replying(tmp_path, SPENT, spend)) == 2
    err = capsys.readouterr().err
    assert err.startswith("Refused: chia rpc get_puzzle_and_solution") and wrong in err


def test_a_node_that_times_out_is_refused(monkeypatch, capsys):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("staunch.fetch.subprocess.run", run)
    assert verify_coin("chia") == 2
    assert "chia rpc get_coin_record_by_name gave no reply in 120 seconds" in capsys.readouterr().err


# --- the commit ------------------------------------------------------------

def verify_cat(recipe, *extra):
    puzzle = fixture("cat_std")["puzzle_reveal"]
    return main(["verify", str(recipe), "--puzzle", puzzle, "-n", str(TIMES), *extra])


def test_a_commit_that_cannot_be_checked_is_refused_unless_allowed(chia_copy, capsys):
    skip_inside_git(chia_copy)
    recipe = write_recipe(chia_copy, "cat_v2", commit="0" * 40)
    assert verify_cat(recipe) == 2
    assert "--allow-unpinned" in capsys.readouterr().err
    assert verify_cat(recipe, "--allow-unpinned", "--json") == 0
    assert json.loads(capsys.readouterr().out)["commit"] == {"named": "0" * 40, "verified": False}
    assert verify_cat(recipe, "--allow-unpinned") == 0
    assert "Source: the working folder, not checked against a commit" in capsys.readouterr().out


def test_a_recipe_with_no_commit_is_not_refused(chia_copy, capsys):
    recipe = write_recipe(chia_copy, "cat_v2")
    raw = json.loads(recipe.read_text())
    raw.pop("commit", None)
    recipe.write_text(json.dumps(raw))
    assert verify_cat(recipe, "--json") == 0
    assert json.loads(capsys.readouterr().out)["commit"] == {"named": None, "verified": False}


def test_a_checked_commit_is_reported(chia_copy, tmp_path, capsys):
    git(chia_copy, "init", "-q")
    head = commit_all(chia_copy)
    recipe = write_recipe(tmp_path, "cat_v2", commit=head)      # outside, so the checkout stays clean
    root = ["--root", str(chia_copy)]
    assert verify_cat(recipe, *root, "--json") == 0
    assert json.loads(capsys.readouterr().out)["commit"] == {"named": head, "verified": True}
    assert verify_cat(recipe, *root) == 0
    assert f"Source: commit {head}, checked" in capsys.readouterr().out


def test_build_honours_allow_unpinned(chia_copy, capsys):
    skip_inside_git(chia_copy)
    command = ["build", str(write_recipe(chia_copy, "cat_v2", commit="0" * 40)), "-n", str(TIMES)]
    assert main(command) == 2
    assert "--allow-unpinned" in capsys.readouterr().err
    assert main([*command, "--allow-unpinned"]) == 0
    assert capsys.readouterr().out.startswith("37bef360ee858133b69d595a906dc45d01af50379dad515eb9518abb7c1d2a7a")


# --- the fence -------------------------------------------------------------

@needs_landlock
def test_the_report_says_the_compile_was_fenced(chia_copy, capsys):
    recipe = write_recipe(chia_copy, "cat_v2")
    assert verify_cat(recipe) == 0
    assert "  Fence: on, the compile could read only the project's own files\n" in capsys.readouterr().out
    assert verify_cat(recipe, "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fenced"] is True and not any("fenced" in w for w in out["warnings"])


def test_unfenced_is_reported(chia_copy, capsys):
    recipe = write_recipe(chia_copy, "cat_v2")
    assert verify_cat(recipe, "--unfenced") == 0
    out = capsys.readouterr().out
    assert "  Fence: off (--unfenced)\n" in out and "Warning: the compile was not fenced" in out
    assert verify_cat(recipe, "--unfenced", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fenced"] is False and any("not fenced" in w for w in out["warnings"])


@pytest.mark.parametrize("command", ["build", "verify"])
def test_no_fence_is_a_refusal_that_unfenced_gets_past(command, monkeypatch, capsys, native):
    child_with(monkeypatch, 'def landlock_abi():\n    raise FenceError("no Landlock here")')
    args = [command, str(CHIA / "cat_v2.recipe.json"), "-n", str(TIMES)]
    if command == "verify":
        args += ["--puzzle", fixture("cat_std")["puzzle_reveal"]]
    assert main(args) == 2
    err = capsys.readouterr().err
    assert err.startswith("Refused: ") and "no Landlock here" in err and "--unfenced" in err
    assert main([*args, "--unfenced"]) == 0


# --- Staunch itself breaking down ----------------------------------------------

@pytest.mark.parametrize("error", [MemoryError(), RecursionError("too deep"), RuntimeError("a bug"), KeyError("x")],
                         ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("command", ["build", "verify"])
def test_a_crash_is_never_the_no_match_code(command, error, monkeypatch, capsys):
    def crash(*args, **kwargs):
        raise error
    monkeypatch.setattr(cli, "rebuild" if command == "build" else "verify_hash", crash)
    args = [command, str(CHIA / "cat_v2.recipe.json")] + (["--hash", "00" * 32] if command == "verify" else [])
    assert main(args) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "Traceback" in err and type(error).__name__ in err       # what went wrong is still shown
    assert err.splitlines()[-1].startswith("Refused: Staunch itself broke down")


def test_a_recipe_nested_too_deeply_to_read_is_refused(tmp_path):
    recipe = tmp_path / "deep.json"
    recipe.write_text("[" * 200_000)
    done = subprocess.run([sys.executable, "-m", "staunch", "build", str(recipe)], capture_output=True, text=True)
    assert done.returncode == 2, done.stderr
