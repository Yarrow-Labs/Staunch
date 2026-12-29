"""A "no match" from a source that compiles more than one way: compile more before saying so.

All but the last test swap the compiler for a script of programs.
"""
import itertools
import json

import pytest
from clvm import SExp

from conftest import FIXTURES
from staunch import build, program, verify
from staunch.cli import main
from staunch.recipe import load
from staunch.verify import Result
from test_verify import commit_all, git

pytestmark = pytest.mark.usefixtures("native")     # test_box.py has the box's own tests
A, B, RARE, ABSENT = (program.to_bytes(SExp.to([1, n])) for n in (10, 11, 12, 13))


def mod_hash(blob: bytes) -> bytes:
    return program.tree_hash(program.from_bytes(blob))


@pytest.fixture(autouse=True)
def few_compiles(monkeypatch):
    """Replaces conftest's: these tests use the real limits, but may have rounds as small as `times`."""
    monkeypatch.setattr(verify, "ROUND", 1)


@pytest.fixture
def compiler(monkeypatch):
    """Make compile number i (from 0) give `script(i)`. Returns the arguments of every compile so far."""
    def use(script):
        calls, numbers = [], itertools.count()

        def stub(source, include, **kwargs):
            number = next(numbers)
            calls.append({"source": source, "include": include, **kwargs})
            return script(number)

        monkeypatch.setattr(build, "compile_once", stub)
        return calls
    return use


def listed(*programs):
    """A script: these programs in turn, then A for ever."""
    return lambda i: programs[i] if i < len(programs) else A


def recipe_file(folder, *, pinned=False, **more):
    folder.mkdir(exist_ok=True)
    (folder / "main.clsp").write_text("(mod (X) X)\n")
    if pinned:
        git(folder, "init", "-q")
        more["commit"] = commit_all(folder)
    path = folder / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp",
                                "compiler": f"clvm_tools_rs {build.compiler_version()}", **more}))
    return path


def check(kind, recipe, wanted: bytes, times=4, **options):
    """Verify the program `wanted`, as a revealed puzzle or as a hash."""
    if kind == "puzzle":
        return verify.verify_puzzle(recipe, program.from_bytes(wanted), times, **options)
    return verify.verify_hash(recipe, mod_hash(wanted), times, **options)


KINDS = pytest.mark.parametrize("kind", ["puzzle", "hash"])


@KINDS
def test_a_rare_program_first_seen_in_round_3_matches_and_stops_there(tmp_path, compiler, kind):
    calls = compiler(listed(*[A] * 9, RARE))
    notices = []
    report = check(kind, load(recipe_file(tmp_path / "r")), RARE, on_more=lambda *a: notices.append(a))
    assert report.result == Result.CODE_MATCH
    assert len(calls) == report.build.compiles == 12
    assert [v.count for v in report.build.variants] == [11, 1]
    assert report.build.mod_hashes == [mod_hash(A), mod_hash(RARE)] and report.variant == 1
    unstable = next(w for w in report.warnings if "unstable" in w)
    assert "12 compiles gave 2 different programs" in unstable and "11 of 12" in unstable and "1 of 12" in unstable
    assert any("variant 2" in w for w in report.warnings) == (kind == "puzzle")
    assert not any("not found" in d for d in report.details)
    assert notices == [(4, 128)]                        # once, not once a round


@KINDS
def test_the_order_and_the_variant_number_cover_every_round(tmp_path, compiler, kind):
    compiler(listed(A, A, A, B, B, B, B, RARE))         # A leads after round 1, B after round 2
    report = check(kind, load(recipe_file(tmp_path / "r")), RARE)
    assert report.build.mod_hashes == [mod_hash(B), mod_hash(A), mod_hash(RARE)]
    assert [v.count for v in report.build.variants] == [4, 3, 1]
    assert report.variant == 2


@KINDS
@pytest.mark.parametrize("script, limit, programs", [
    (listed(), 128, 1),
    (listed(B), 512, 2),                                # two seen in the first round
    (lambda i: B if i == 100 else A, 512, 2),           # the second turns up later
], ids=["one program", "two from the start", "two later"])
def test_where_it_gives_up(tmp_path, compiler, kind, script, limit, programs):
    calls = compiler(script)
    report = check(kind, load(recipe_file(tmp_path / "r")), ABSENT, 16)
    assert report.result == Result.NO_MATCH and report.variant is None and report.location is None
    assert len(calls) == report.build.compiles == limit
    assert sum(v.count for v in report.build.variants) == limit
    assert len(report.build.variants) == programs
    [said] = [d for d in report.details if "not found" in d]
    assert f"not found in {limit} compiles" in said
    if programs == 1:
        assert "one program" in said and "not proof" in said
    else:
        assert "2 different programs" in said and "not seen is still possible" in said


@pytest.mark.parametrize("times, most, script, compiles", [
    (16, 40, listed(), 40),             # a last, shorter round
    (16, 600, listed(B), 600),          # replaces the higher limit too
    (16, 20, listed(B), 20),
    (16, 16, listed(B), 16),            # not above -n: no more
    (16, 1, listed(), 16),
    (200, None, listed(), 200),         # -n past the lower limit
    (200, None, listed(B), 512),        # ... but the source is unstable
])
def test_the_limit_can_be_given(tmp_path, compiler, times, most, script, compiles):
    calls = compiler(script)
    notices = []
    report = check("hash", load(recipe_file(tmp_path / "r")), ABSENT, times, most=most,
                   on_more=lambda *a: notices.append(a))
    assert len(calls) == report.build.compiles == compiles
    assert bool(notices) == (compiles > times)


def test_the_notice_is_given_again_when_the_limit_goes_up(tmp_path, compiler):
    compiler(lambda i: B if i == 40 else A)
    notices = []
    check("hash", load(recipe_file(tmp_path / "r")), ABSENT, 16, on_more=lambda *a: notices.append(a))
    assert notices == [(16, 128), (48, 512)]


def test_a_small_first_round_does_not_make_the_rest_small(tmp_path, compiler, monkeypatch):
    monkeypatch.setattr(verify, "ROUND", 16)
    compiler(listed())
    rounds, real = [], build.compile_many
    monkeypatch.setattr(build, "compile_many", lambda s, i, times, **k: rounds.append(times) or real(s, i, times, **k))
    check("hash", load(recipe_file(tmp_path / "r")), ABSENT, 1, most=40)
    assert rounds == [1, 16, 16, 7]


def test_the_limits_are_read_when_called(tmp_path, compiler, monkeypatch):
    monkeypatch.setattr(verify, "MAX_COMPILES", 12)
    calls = compiler(listed())
    check("hash", load(recipe_file(tmp_path / "r")), ABSENT)
    assert len(calls) == 12


@pytest.mark.parametrize("flag, compiles", [([], 128), (["--max-compiles", "24"], 24),
                                            (["--max-compiles", "3"], 4)])
def test_the_max_compiles_flag(tmp_path, compiler, capsys, flag, compiles):
    calls = compiler(listed())
    assert main(["verify", str(recipe_file(tmp_path / "r")), "--hash", "00" * 32, "-n", "4", *flag]) == 1
    assert len(calls) == compiles
    out, err = capsys.readouterr()
    assert f"not found in {compiles} compiles" in out
    assert bool(err) == (compiles > 4)


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "many", ""])
def test_a_bad_max_compiles_is_refused(capsys, value):
    with pytest.raises(SystemExit) as stop:
        main(["verify", "r.json", "--hash", "00" * 32, f"--max-compiles={value}"])
    assert stop.value.code == 2
    assert "--max-compiles: must be a whole number of at least 1" in capsys.readouterr().err


def test_build_compiles_exactly_n_times(tmp_path, compiler, capsys):
    calls = compiler(listed(B))
    path = str(recipe_file(tmp_path / "r"))
    assert main(["build", path, "-n", "5"]) == 0
    assert len(calls) == 5
    with pytest.raises(SystemExit):
        main(["build", path, "--max-compiles", "9"])


@KINDS
def test_a_match_in_the_first_round_compiles_no_more(tmp_path, compiler, kind):
    calls = compiler(listed())
    assert check(kind, load(recipe_file(tmp_path / "r")), A).result == Result.CODE_MATCH
    assert len(calls) == 4


def test_values_that_differ_compile_no_more(tmp_path, compiler):
    calls = compiler(listed())
    r = load(recipe_file(tmp_path / "r", curry=[{"int": 1}]))
    puzzle = program.curry(program.from_bytes(A), [SExp.to(2)])
    assert verify.verify_puzzle(r, puzzle, 4).result == Result.VALUES_DIFFER
    assert verify.verify_hash(r, mod_hash(A), 4).result == Result.VALUES_DIFFER
    assert len(calls) == 8


def test_a_hash_check_with_open_values_compiles_no_more(tmp_path, compiler, capsys):
    calls = compiler(listed())
    path = recipe_file(tmp_path / "r", curry=[{"int": 1}, {"any": True}])
    assert main(["verify", str(path), "--hash", "00" * 32, "-n", "4"]) == 1
    out, err = capsys.readouterr()
    assert len(calls) == 4 and err == ""
    assert "leaves some values open" in out and "not found in 4 compiles" in out


def test_a_puzzle_check_with_open_values_does_compile_more(tmp_path, compiler):
    compiler(listed(*[A] * 5, RARE))
    r = load(recipe_file(tmp_path / "r", curry=[{"any": True}]))
    puzzle = program.curry(program.from_bytes(RARE), [SExp.to(2)])
    assert verify.verify_puzzle(r, puzzle, 4).result == Result.MATCH


def test_the_notice_goes_to_stderr_and_json_stays_clean(tmp_path, compiler, capsys):
    compiler(listed())
    assert main(["verify", str(recipe_file(tmp_path / "r")), "--hash", "00" * 32, "--json"]) == 1
    out, err = capsys.readouterr()
    assert err == ("No match in 16 compiles; compiling up to 128 times in case the source compiles "
                   "more than one way.\n")
    report = json.loads(out)
    assert report["result"] == "no-match"
    assert report["variants"] == [{"mod_hash": mod_hash(A).hex(), "compiles": 128, "of": 128}]
    assert any("not found in 128 compiles" in d for d in report["details"])


def test_the_library_prints_nothing(tmp_path, compiler, capsys):
    compiler(listed())
    check("puzzle", load(recipe_file(tmp_path / "r")), ABSENT)
    assert capsys.readouterr() == ("", "")


def test_strict_sees_a_program_from_a_later_round(tmp_path, compiler):
    compiler(listed(*[A] * 5, RARE))
    path = str(recipe_file(tmp_path / "r"))
    assert main(["verify", path, "--hash", mod_hash(RARE).hex(), "-n", "4", "--strict"]) == 3


def test_a_pinned_check_compiles_the_same_export_in_every_round(tmp_path, compiler, monkeypatch):
    repo = tmp_path / "repo"
    path = recipe_file(repo, pinned=True)
    exports, preflights, seen = [], [], []
    real_export, real_preflight = verify._export, verify._preflight
    monkeypatch.setattr(verify, "_export", lambda r: exports.append(r) or real_export(r))
    monkeypatch.setattr(verify, "_preflight", lambda r, **kw: preflights.append(r) or real_preflight(r, **kw))

    def script(number):
        if number == 0:                         # HEAD moves on, then the tree is edited again
            (repo / "main.clsp").write_text("(mod (X) 1)\n")
            commit_all(repo)
            (repo / "main.clsp").write_text("(mod (X) 2)\n")
        seen.append(calls[number]["source"].read_text())
        return A

    calls = compiler(script)
    report = check("hash", load(path), ABSENT, most=12, timeout=77)
    assert report.build.pinned and len(calls) == 12
    assert len(exports) == len(preflights) == 1
    assert seen == ["(mod (X) X)\n"] * 12
    for key in ("source", "readable", "fenced", "timeout"):
        assert len({call[key] for call in calls}) == 1, key
    assert calls[0]["fenced"] is True and calls[0]["timeout"] == 77
    assert not calls[0]["source"].is_relative_to(repo)
    assert calls[0]["source"].is_relative_to(calls[0]["readable"])


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
def test_a_failure_in_a_later_round_is_a_refusal(tmp_path, compiler, capsys, pinned):
    path = recipe_file(tmp_path / "repo", pinned=pinned)

    def script(number):
        if number == 6:
            raise build.BuildError(f"compile failed for {calls[number]['source']}: stopped")
        return A

    calls = compiler(script)
    assert main(["verify", str(path), "--hash", "00" * 32, "-n", "4"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert f"Refused: compile failed for {path.parent / 'main.clsp'}: stopped" in err


def test_a_rare_program_of_the_real_compiler_is_found():
    """This source compiles to the program below about 1 time in 8, and 1 in 14 in one run of 200.

    Even at 1 in 20, all 512 compiles miss it with a chance of 0.95**512, under 1 in 10**11.
    `most` also lifts the limit of 128 for a source that has so far given one program.
    """
    r = load(FIXTURES / "unstable" / "two_way.recipe.json")
    rare = bytes.fromhex("9bde1c11c9705aba87d23b50e0b4770295a1f16b62df2229bac7ee48f109a6cd")
    report = verify.verify_hash(r, rare, most=512)
    assert report.result == Result.CODE_MATCH
    assert report.build.mod_hashes[report.variant] == rare
