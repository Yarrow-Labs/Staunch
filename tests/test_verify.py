"""Verification against real mainnet puzzles, each with a control that must fail."""
import json
import shutil
import subprocess

import pytest
from clvm import SExp

from conftest import CHIA, TIMES, WARP, reveal, write_recipe
from staunch import build, layers, program, verify
from staunch.recipe import RecipeError, load
from staunch.verify import Result


def cat_values():
    """The real CAT coin's three curried values, as recipe values."""
    _, args = program.uncurry(reveal("cat_std"))
    return [{"bytes": args[0].as_atom().hex()}, {"bytes": args[1].as_atom().hex()},
            {"hash": program.tree_hash(args[2]).hex()}]


def test_cat_code_matches_a_real_cat(chia_copy):
    report = verify.verify_puzzle(load(CHIA / "cat_v2.recipe.json"), reveal("cat_std"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == []          # the CAT2 code is the whole puzzle


def test_cat_with_every_value_pinned_is_a_full_match(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", curry=cat_values()))
    report = verify.verify_puzzle(r, reveal("cat_std"), TIMES)
    assert report.result == Result.MATCH, report.details
    assert all("matches" in d for d in report.details)


def test_control_one_changed_curried_value(chia_copy):
    values = cat_values()
    tail = bytearray.fromhex(values[1]["bytes"])
    tail[-1] ^= 1
    values[1] = {"bytes": tail.hex()}
    report = verify.verify_puzzle(load(write_recipe(chia_copy, "cat_v2", curry=values)), reveal("cat_std"), TIMES)
    assert report.result == Result.VALUES_DIFFER
    assert [i for i, d in enumerate(report.details) if "DIFFERS" in d] == [1]


def test_control_wrong_number_of_values(chia_copy):
    report = verify.verify_puzzle(load(write_recipe(chia_copy, "cat_v2", curry=cat_values()[:2])),
                                  reveal("cat_std"), TIMES)
    assert report.result == Result.VALUES_DIFFER


def test_any_slot_is_reported_not_checked(chia_copy):
    values = cat_values()
    values[2] = {"any": True}
    report = verify.verify_puzzle(load(write_recipe(chia_copy, "cat_v2", curry=values)), reveal("cat_std"), TIMES)
    assert report.result == Result.MATCH
    assert "left open" in report.details[2]


def test_control_one_changed_byte_of_source(chia_copy):
    source = chia_copy / "cat_puzzles" / "cat_v2.clsp"
    text = source.read_text()
    assert text.count("(defconstant RING_MORPH_BYTE 0xcb)") == 1
    source.write_text(text.replace("(defconstant RING_MORPH_BYTE 0xcb)", "(defconstant RING_MORPH_BYTE 0xcc)"))
    report = verify.verify_puzzle(load(write_recipe(chia_copy, "cat_v2")), reveal("cat_std"), TIMES)
    assert report.result == Result.NO_MATCH


def test_control_one_changed_byte_of_the_puzzle():
    # Change one atom inside the CAT code itself, keep the real values.
    mod, args = program.uncurry(reveal("cat_std"))
    blob = bytearray(program.to_bytes(mod))
    at = blob.index(bytes([0x81, 0xcb]))          # RING_MORPH_BYTE as a one-byte atom
    blob[at + 1] = 0xcc
    tampered = program.curry(program.from_bytes(bytes(blob)), args)
    report = verify.verify_puzzle(load(CHIA / "cat_v2.recipe.json"), tampered, TIMES)
    assert report.result == Result.NO_MATCH


def test_inner_layer_found_through_the_cat():
    report = verify.verify_puzzle(load(CHIA / "standard_wallet.recipe.json"), reveal("cat_std"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == ["CAT2, curried value 2"]


def test_singleton_code_matches_a_real_singleton():
    report = verify.verify_puzzle(load(CHIA / "singleton_v1_1.recipe.json"), reveal("singleton"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == []


def test_control_wrong_code_for_the_coin():
    report = verify.verify_puzzle(load(CHIA / "cat_v2.recipe.json"), reveal("std"), TIMES)
    assert report.result == Result.NO_MATCH
    assert "not anywhere in this puzzle" in report.details[-1]


# --- searching inside wrappers ------------------------------------------------

def test_nft_state_layer_found_inside_the_singleton():
    report = verify.verify_puzzle(load(CHIA / "nft_state_layer.recipe.json"), reveal("nft"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == ["singleton v1_1, curried value 1"]


def test_nft_ownership_layer_found_two_wrappers_down():
    report = verify.verify_puzzle(load(CHIA / "nft_ownership_layer.recipe.json"), reveal("nft"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == ["singleton v1_1, curried value 1", "NFT state layer, curried value 3"]


def test_plot_nft_found_inside_the_older_singleton():
    report = verify.verify_puzzle(load(CHIA / "pool_member.recipe.json"), reveal("plot_nft"), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == ["singleton v1 (older), curried value 1"]


def test_control_code_not_in_the_nft():
    report = verify.verify_puzzle(load(CHIA / "pool_member.recipe.json"), reveal("nft"), TIMES)
    assert report.result == Result.NO_MATCH


def wallet(key: bytes) -> SExp:
    r = load(CHIA / "standard_wallet.recipe.json")
    return program.curry(program.from_bytes(build.compile_once(r.source, r.include)), [SExp.to(key)])


def test_the_shallowest_of_equal_matches_is_reported():
    holder = SExp.to([b"\x01", b"\x09"])           # any program; not a known puzzle
    puzzle = program.curry(holder, [wallet(b"\xaa" * 48), program.curry(holder, [wallet(b"\xbb" * 48)])])
    report = verify.verify_puzzle(load(CHIA / "standard_wallet.recipe.json"), puzzle, TIMES)
    assert report.result == Result.CODE_MATCH
    assert len(report.location) == 1 and report.location[0].endswith("curried value 0")


def test_a_deeper_full_match_beats_a_shallower_partial_one(chia_copy):
    holder = SExp.to([b"\x01", b"\x09"])
    puzzle = program.curry(holder, [wallet(b"\xaa" * 48), program.curry(holder, [wallet(b"\xbb" * 48)])])
    r = load(write_recipe(chia_copy, "standard_wallet", curry=[{"bytes": "bb" * 48}]))
    report = verify.verify_puzzle(r, puzzle, TIMES)
    assert report.result == Result.MATCH
    assert len(report.location) == 2


def test_the_search_is_bounded(monkeypatch):
    monkeypatch.setattr(verify, "MAX_PLACES", 1)
    report = verify.verify_puzzle(load(CHIA / "nft_ownership_layer.recipe.json"), reveal("nft"), TIMES)
    assert report.result == Result.NO_MATCH
    assert any("search stopped" in w for w in report.warnings)


# --- by hash ---------------------------------------------------------------

def wallet_pk():
    return program.uncurry(reveal("std"))[1][0].as_atom().hex()


def test_hash_of_a_wallet_coin_with_its_key_pinned(chia_copy):
    r = load(write_recipe(chia_copy, "standard_wallet", curry=[{"bytes": wallet_pk()}]))
    report = verify.verify_hash(r, program.tree_hash(reveal("std")), TIMES)
    assert report.result == Result.MATCH


def test_control_hash_with_the_wrong_key(chia_copy):
    pk = bytearray.fromhex(wallet_pk())
    pk[0] ^= 1
    r = load(write_recipe(chia_copy, "standard_wallet", curry=[{"bytes": pk.hex()}]))
    assert verify.verify_hash(r, program.tree_hash(reveal("std")), TIMES).result == Result.NO_MATCH


def test_hash_of_the_bare_code():
    report = verify.verify_hash(load(CHIA / "cat_v2.recipe.json"), layers.CAT_V2, TIMES)
    assert report.result == Result.CODE_MATCH


def test_hash_of_the_bare_code_with_curry_empty_is_a_full_match(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", curry=[]))
    assert verify.verify_hash(r, layers.CAT_V2, TIMES).result == Result.MATCH


def test_control_hash_of_the_bare_code_when_values_are_expected(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", curry=cat_values()))
    assert verify.verify_hash(r, layers.CAT_V2, TIMES).result == Result.VALUES_DIFFER


def test_a_wrapped_hash_cannot_be_unwrapped_and_says_so():
    report = verify.verify_hash(load(CHIA / "standard_wallet.recipe.json"),
                                program.tree_hash(reveal("cat_std")), TIMES)
    assert report.result == Result.NO_MATCH
    assert "cannot be unwrapped" in report.details[0]


# --- code curried in steps -------------------------------------------------

def wallet_code() -> SExp:
    r = load(CHIA / "standard_wallet.recipe.json")
    return program.from_bytes(build.compile_once(r.source, r.include))


def in_two_steps() -> SExp:
    """The wallet code curried with one value, then with another on top."""
    return program.curry(program.curry(wallet_code(), [SExp.to(b"\x11" * 32)]), [SExp.to(b"\x22" * 48)])


def test_code_curried_in_two_steps_is_found():
    report = verify.verify_puzzle(load(CHIA / "standard_wallet.recipe.json"), in_two_steps(), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == []
    assert "2 steps" in report.details[0]
    assert len(report.details) == 3                     # the note, then both values in order


def test_values_from_every_step_are_checked_in_order(chia_copy):
    r = load(write_recipe(chia_copy, "standard_wallet", curry=[{"bytes": "11" * 32}, {"bytes": "22" * 48}]))
    assert verify.verify_puzzle(r, in_two_steps(), TIMES).result == Result.MATCH


def test_control_values_from_two_steps_in_the_wrong_order(chia_copy):
    r = load(write_recipe(chia_copy, "standard_wallet", curry=[{"bytes": "22" * 48}, {"bytes": "11" * 32}]))
    assert verify.verify_puzzle(r, in_two_steps(), TIMES).result == Result.VALUES_DIFFER


def test_three_steps_inside_a_wrapper(chia_copy):
    three = program.curry(in_two_steps(), [SExp.to(b"\x33")])
    puzzle = program.curry(SExp.to([b"\x01", b"\x09"]), [three])
    r = load(write_recipe(chia_copy, "standard_wallet",
                          curry=[{"bytes": "11" * 32}, {"bytes": "22" * 48}, {"bytes": "33"}]))
    report = verify.verify_puzzle(r, puzzle, TIMES)
    assert report.result == Result.MATCH
    assert len(report.location) == 1 and "3 steps" in report.details[0]


def test_a_precurried_mod_takes_the_outer_values_only(chia_copy):
    """A published mod with values baked in: `precurry` names them, `curry` the rest."""
    r = load(write_recipe(chia_copy, "standard_wallet",
                          precurry=[{"bytes": "11" * 32}], curry=[{"bytes": "22" * 48}]))
    report = verify.verify_puzzle(r, in_two_steps(), TIMES)
    assert report.result == Result.MATCH
    assert len(report.details) == 1                     # one step on top of the published mod


def test_control_a_wrong_precurry_is_not_the_code(chia_copy):
    r = load(write_recipe(chia_copy, "standard_wallet", precurry=[{"bytes": "99" * 32}]))
    assert verify.verify_puzzle(r, in_two_steps(), TIMES).result == Result.NO_MATCH


@pytest.mark.parametrize("recipe, coin, location", [
    ("portal_receiver", "warp_portal", ["singleton v1_1, curried value 1"]),
    ("message_coin", "warp_message_coin", []),
    ("burn_inner_puzzle", "warp_burn", ["CAT2, curried value 2"]),
])
def test_warp_green_puzzles_curried_in_two_steps_on_mainnet(recipe, coin, location):
    report = verify.verify_puzzle(load(WARP / f"{recipe}.recipe.json"), reveal(coin), TIMES)
    assert report.result == Result.CODE_MATCH
    assert report.location == location
    assert "2 steps" in report.details[0]


# --- an unstable source -------------------------------------------------

def test_two_variants_are_reported_and_either_can_match(monkeypatch, native):
    r = load(CHIA / "standard_wallet.recipe.json")
    real = build.compile_once(r.source, r.include)
    other = program.to_bytes(SExp.to([b"\x01", b"\x01"]))
    outputs = iter([other, real, other, other])
    monkeypatch.setattr(build, "compile_once", lambda source, include, *, readable=None, fenced=True, timeout=None: next(outputs))
    report = verify.verify_puzzle(r, reveal("std"), 4)
    assert report.result == Result.CODE_MATCH
    assert [v.count for v in report.build.variants] == [3, 1]
    assert report.variant == 1
    assert any("unstable" in w for w in report.warnings)
    assert any("variant 2" in w for w in report.warnings)


# --- refusals -------------------------------------------------------------

def test_refuses_a_different_compiler_version(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", compiler="clvm_tools_rs 0.1.48"))
    with pytest.raises(RecipeError, match="0.1.48"):
        verify.verify_puzzle(r, reveal("cat_std"), TIMES)


def test_refuses_a_missing_include(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", include=["."]))
    with pytest.raises(build.BuildError, match="cat_truths"):
        verify.verify_puzzle(r, reveal("cat_std"), TIMES)


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(folder), "PATH": "/usr/bin:/bin"})


def test_commit_is_checked(chia_copy, tmp_path):
    git(chia_copy, "init", "-q")
    git(chia_copy, "add", ".")
    git(chia_copy, "commit", "-qm", "fixture")
    head = subprocess.run(["git", "-C", str(chia_copy), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    outside = tmp_path / "recipes"
    outside.mkdir()
    good = load(write_recipe(outside, "cat_v2", commit=head), root=chia_copy)
    assert verify.preflight(good) == []
    wrong = load(write_recipe(outside, "cat_v2", commit="0" * 40), root=chia_copy)
    with pytest.raises(RecipeError, match="checkout is at"):
        verify.preflight(wrong)
    (chia_copy / "cat_puzzles" / "cat_v2.clsp").write_text("(mod () 1)")
    with pytest.raises(RecipeError, match="uncommitted"):
        verify.preflight(good)


def commit_all(folder) -> str:
    """Commit everything in `folder`'s repository; return the commit."""
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "fixture")
    return subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()


def mod_hash(recipe, *, fenced=True) -> str:
    built = verify.rebuild(recipe, TIMES, fenced=fenced)
    assert len(built.mod_hashes) == 1
    return built.mod_hashes[0].hex()


def shadow_repo(repo):
    """A repository whose include path has a folder, "early", that ignores its .clib files."""
    (repo / "early").mkdir(parents=True)
    (repo / "inc").mkdir()
    (repo / "early" / "README").write_text("searched first\n")
    (repo / "inc" / "k.clib").write_text("((defconstant K 1))\n")
    (repo / "main.clsp").write_text("(mod (X) (include k.clib) (+ X K))\n")
    (repo / ".gitignore").write_text("early/*.clib\n")
    git(repo, "init", "-q")
    return commit_all(repo)


def small_recipe(folder, root, **changes):
    raw = {"staunch": 1, "source": "main.clsp", "include": ["early", "inc"],
           "compiler": f"clvm_tools_rs {build.compiler_version()}", **changes}
    path = folder / "small.recipe.json"
    path.write_text(json.dumps(raw))
    return load(path, root=root)


def test_a_pinned_recipe_builds_what_an_unpinned_one_does(chia_copy, tmp_path):
    git(chia_copy, "init", "-q")
    head = commit_all(chia_copy)
    expected = "37bef360ee858133b69d595a906dc45d01af50379dad515eb9518abb7c1d2a7a"
    assert mod_hash(load(write_recipe(tmp_path, "cat_v2", commit=head), root=chia_copy)) == expected
    assert mod_hash(load(CHIA / "cat_v2.recipe.json")) == expected


def test_an_ignored_file_cannot_shadow_a_committed_one(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    pinned = small_recipe(tmp_path, repo, commit=head)
    clean = mod_hash(pinned)
    (repo / "early" / "k.clib").write_text("((defconstant K 2))\n")
    assert verify.preflight(pinned) == []      # git status does not show it
    assert mod_hash(pinned) == clean
    assert mod_hash(small_recipe(tmp_path, repo)) != clean   # control: the working tree has it


def test_an_edit_git_status_does_not_show_is_not_compiled(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    pinned = small_recipe(tmp_path, repo, commit=head)
    clean = mod_hash(pinned)
    git(repo, "update-index", "--assume-unchanged", "inc/k.clib")
    (repo / "inc" / "k.clib").write_text("((defconstant K 2))\n")
    assert verify.preflight(pinned) == []
    assert mod_hash(pinned) == clean
    assert mod_hash(small_recipe(tmp_path, repo)) != clean


def test_the_root_may_be_a_subfolder_of_the_repository(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo / "sub")
    shutil.rmtree(repo / "sub" / ".git")
    git(repo, "init", "-q")
    head = commit_all(repo)
    pinned = small_recipe(tmp_path, repo / "sub", commit=head)
    clean = mod_hash(pinned)
    (repo / "sub" / "early" / "k.clib").write_text("((defconstant K 2))\n")
    assert mod_hash(pinned) == clean
    assert mod_hash(small_recipe(tmp_path, repo / "sub")) != clean


def test_a_pinned_build_leaves_the_repository_alone(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    (repo / "notes.txt").write_text("untracked\n")

    def state():
        status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--ignored"],
                                capture_output=True, text=True, check=True).stdout
        return status, sorted(p for p in repo.rglob("*") if ".git" not in p.parts)

    before = state()
    verify.rebuild(small_recipe(tmp_path, repo, commit=head), 1)
    assert state() == before


def test_a_path_missing_from_the_commit_is_refused(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    (repo / "empty").mkdir()     # git does not record an empty folder
    with pytest.raises(RecipeError, match="empty is not in commit"):
        verify.rebuild(small_recipe(tmp_path, repo, commit=head, include=["empty", "inc"]), 1)
    assert verify.rebuild(small_recipe(tmp_path, repo, include=["empty", "inc"]), 1)


def test_a_pinned_compile_error_names_the_real_file(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo)
    (repo / "main.clsp").write_text("(mod (X) (include missing.clib) X)\n")
    head = commit_all(repo)
    with pytest.raises(build.BuildError) as error:
        verify.rebuild(small_recipe(tmp_path, repo, commit=head), 1)
    assert f"compile failed for {repo / 'main.clsp'}" in str(error.value)
    assert "staunch-" not in str(error.value)


def linked_repo(tmp_path, links, include=("early", "inc")):
    """`shadow_repo` plus `links` (path: target), committed; returns the repo and a pinned recipe."""
    repo = tmp_path / "repo"
    shadow_repo(repo)
    for path, target in links.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).unlink(missing_ok=True)
        (repo / path).symlink_to(target)
    head = commit_all(repo)
    return repo, small_recipe(tmp_path, repo, commit=head, include=list(include))


def outside_file(tmp_path):
    """A .clib beside the repository, not in it."""
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "k.clib").write_text("((defconstant K 2))\n")
    return tmp_path / "outside" / "k.clib"


def refused_link(recipe) -> str:
    with pytest.raises(RecipeError, match="symlink leading outside") as error:
        verify.rebuild(recipe, 1)
    message = str(error.value)
    assert "staunch-" not in message and "--allow-unpinned" not in message
    return message


def test_an_absolute_symlink_is_refused_in_a_pinned_build(tmp_path):
    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "k.clib").write_text("((defconstant K 1))\n")
    repo, pinned = linked_repo(tmp_path, {"inc/k.clib": repo / "real" / "k.clib"})
    assert str(repo / "inc" / "k.clib") in refused_link(pinned)
    assert verify.rebuild(small_recipe(tmp_path, repo), 1, sealed=False)      # control: the working tree follows it


def test_a_relative_symlink_out_of_the_repository_is_refused(tmp_path):
    outside_file(tmp_path)
    repo, pinned = linked_repo(tmp_path, {"inc/k.clib": "../../outside/k.clib"})
    assert str(repo / "inc" / "k.clib") in refused_link(pinned)
    assert verify.rebuild(small_recipe(tmp_path, repo), 1, fenced=False)


def test_a_symlink_within_the_commit_is_followed_to_the_commits_file(tmp_path):
    plain = tmp_path / "plain"
    expected = mod_hash(small_recipe(tmp_path, plain, commit=shadow_repo(plain)))
    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "k.clib").write_text("((defconstant K 1))\n")
    repo, pinned = linked_repo(tmp_path, {"inc/k.clib": "../real/k.clib"})
    assert mod_hash(pinned) == expected
    git(repo, "update-index", "--assume-unchanged", "real/k.clib")
    (repo / "real" / "k.clib").write_text("((defconstant K 2))\n")
    assert mod_hash(pinned) == expected
    assert mod_hash(small_recipe(tmp_path, repo)) != expected   # control: the working tree has the edit


def test_an_include_folder_that_is_a_symlink_out_of_the_commit_is_refused(tmp_path):
    outside = outside_file(tmp_path).parent
    repo, committed = linked_repo(tmp_path, {"linked": outside})
    head = committed.commit
    with pytest.raises(RecipeError, match="outside the checkout"):     # as it stands, loading refuses it
        small_recipe(tmp_path, repo, commit=head, include=["linked", "inc"])
    # A real folder in the working tree, hidden from git, gets past loading; the commit still has the link.
    git(repo, "update-index", "--assume-unchanged", "linked")
    (repo / "linked").unlink()
    (repo / "linked").mkdir()
    pinned = small_recipe(tmp_path, repo, commit=head, include=["linked", "inc"])
    assert str(repo / "linked") in refused_link(pinned)
    assert verify.rebuild(small_recipe(tmp_path, repo, include=["linked", "inc"]), 1)


def test_a_symlink_out_is_found_through_a_symlinked_folder(tmp_path):
    repo = tmp_path / "repo"
    (repo / "shared").mkdir(parents=True)
    (repo / "shared" / "far.clib").symlink_to(outside_file(tmp_path))
    repo, pinned = linked_repo(tmp_path, {"inc/more": "../shared"})
    assert str(repo / "shared" / "far.clib") in refused_link(pinned)
    assert verify.rebuild(small_recipe(tmp_path, repo), 1, fenced=False)


def test_a_symlink_out_beyond_a_subfolder_root_is_named_within_the_repository(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo / "sub")
    shutil.rmtree(repo / "sub" / ".git")
    (repo / "shared").mkdir()
    (repo / "shared" / "far.clib").symlink_to(outside_file(tmp_path))
    (repo / "sub" / "inc" / "more").symlink_to("../../shared")
    git(repo, "init", "-q")
    pinned = small_recipe(tmp_path, repo / "sub", commit=commit_all(repo))
    assert "shared/far.clib in the repository" in refused_link(pinned)


def test_symlink_cycles_within_the_commit_end_and_are_not_refused(tmp_path):
    _, pinned = linked_repo(tmp_path, {"inc/a/to_b": "../b", "inc/b/to_a": "../a",
                                       "inc/up": "..", "inc/self": "self"})
    assert verify.rebuild(pinned, 1)


def swap_repo(tmp_path):
    """`shadow_repo` plus a second source and a second include folder; returns the repo and its commit."""
    repo = tmp_path / "repo"
    shadow_repo(repo)
    (repo / "other.clsp").write_text("(mod (X) (include k.clib) (* X K))\n")
    (repo / "inc2").mkdir()
    (repo / "inc2" / "k.clib").write_text("((defconstant K 2))\n")
    return repo, commit_all(repo)


def swap_source(repo):
    (repo / "main.clsp").unlink()
    (repo / "main.clsp").symlink_to("other.clsp")


def swap_include(repo):
    shutil.rmtree(repo / "inc")
    (repo / "inc").symlink_to("inc2")


@pytest.mark.parametrize("swap", [swap_source, swap_include])
def test_a_file_or_folder_swapped_for_a_link_is_an_uncommitted_change(tmp_path, swap):
    repo, head = swap_repo(tmp_path)
    pinned = small_recipe(tmp_path, repo, commit=head)
    assert verify.preflight(pinned) == []                      # control: before the swap
    swap(repo)
    with pytest.raises(RecipeError, match="uncommitted"):      # loaded before the swap
        verify.preflight(pinned)
    with pytest.raises(RecipeError, match="uncommitted"):      # and after it
        verify.preflight(small_recipe(tmp_path, repo, commit=head))


def test_a_source_under_a_folder_swapped_for_a_link_is_an_uncommitted_change(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo)
    for folder, op in (("x", "+"), ("y", "*")):
        (repo / folder).mkdir()
        (repo / folder / "m.clsp").write_text(f"(mod (X) ({op} X 3))\n")
    head = commit_all(repo)
    pinned = small_recipe(tmp_path, repo, commit=head, source="x/m.clsp")
    assert verify.preflight(pinned) == []
    shutil.rmtree(repo / "x")
    (repo / "x").symlink_to("y")
    with pytest.raises(RecipeError, match="uncommitted"):
        verify.preflight(pinned)


@pytest.mark.parametrize("swap, hidden", [(swap_source, "main.clsp"), (swap_include, "inc/k.clib")])
def test_a_swap_git_status_does_not_show_builds_the_commits_own_file(tmp_path, swap, hidden):
    repo, head = swap_repo(tmp_path)
    clean = mod_hash(small_recipe(tmp_path, repo, commit=head))
    git(repo, "update-index", "--assume-unchanged", hidden)
    (repo / ".git" / "info" / "exclude").write_text("inc\n")     # hides the new include link
    swap(repo)
    pinned = small_recipe(tmp_path, repo, commit=head)
    assert verify.preflight(pinned) == []
    assert mod_hash(pinned) == clean
    assert mod_hash(small_recipe(tmp_path, repo)) != clean      # control: the working tree follows the link


def test_an_ignored_link_the_commit_does_not_have_is_refused(tmp_path):
    repo, head = swap_repo(tmp_path)
    (repo / ".git" / "info" / "exclude").write_text("lnk\n")
    (repo / "lnk").symlink_to("inc2")
    with pytest.raises(RecipeError, match="lnk is not in commit"):
        verify.rebuild(small_recipe(tmp_path, repo, commit=head, include=["lnk"]), 1)
    assert verify.rebuild(small_recipe(tmp_path, repo, include=["lnk"]), 1)     # control: unpinned


def test_a_failing_git_status_is_refused(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    pinned = small_recipe(tmp_path, repo, commit=head)
    assert verify.preflight(pinned) == []
    (repo / ".git" / "index").write_bytes(b"junk")
    with pytest.raises(RecipeError, match="working tree could not be checked.*git said: .*index"):
        verify.preflight(pinned)


def test_a_replace_ref_does_not_change_what_is_compiled(tmp_path):
    repo = tmp_path / "repo"
    head = shadow_repo(repo)
    pinned = small_recipe(tmp_path, repo, commit=head)
    clean = mod_hash(pinned)

    def out(*args, **kwargs):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                              check=True, **kwargs).stdout.strip()

    old = out("rev-parse", "HEAD:inc/k.clib")
    new = out("hash-object", "-w", "--stdin", input="((defconstant K 2))\n")
    git(repo, "replace", old, new)
    assert out("cat-file", "-p", old) == "((defconstant K 2))"      # control: git itself swaps it
    assert mod_hash(pinned) == clean


@pytest.mark.parametrize("changes", [{"source": "link.clsp"}, {"include": ["linked"]}])
def test_a_committed_relative_link_the_recipe_names_still_builds(tmp_path, changes):
    plain = tmp_path / "plain"
    expected = mod_hash(small_recipe(tmp_path, plain, commit=shadow_repo(plain), include=["inc"]))
    _, pinned = linked_repo(tmp_path, {"link.clsp": "main.clsp", "linked": "inc"}, include=["inc"])
    named = small_recipe(tmp_path, pinned.root, commit=pinned.commit, **{"include": ["inc"], **changes})
    assert mod_hash(named) == expected


def test_a_committed_absolute_link_the_recipe_names_is_refused(tmp_path):
    repo, pinned = linked_repo(tmp_path, {"link.clsp": tmp_path / "repo" / "main.clsp"})
    named = small_recipe(tmp_path, repo, commit=pinned.commit, source="link.clsp")
    assert str(repo / "link.clsp") in refused_link(named)
    assert verify.rebuild(small_recipe(tmp_path, repo, source="link.clsp"), 1, sealed=False)      # control: unpinned


def test_a_committed_link_that_leaves_and_returns_is_refused_as_a_link(tmp_path):
    repo, pinned = linked_repo(tmp_path, {"link.clsp": "../repo/main.clsp"})
    named = small_recipe(tmp_path, repo, commit=pinned.commit, source="link.clsp")
    assert str(repo / "link.clsp") in refused_link(named)


# --- submodules -----------------------------------------------------------------

def add_submodule(repo, path, files):
    """Make a project holding `files` (name: text) a submodule of `repo` at `path`."""
    project = repo.parent / "project"
    project.mkdir()
    for name, text in files.items():
        (project / name).write_text(text)
    git(project, "init", "-q")
    commit_all(project)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(project), path)


def submodule_repo(tmp_path, path="early/vendor", files=None):
    """`shadow_repo` with a submodule at `path` (by default holding k.clib with K = 2), committed."""
    repo = tmp_path / "repo"
    shadow_repo(repo)
    add_submodule(repo, path, files or {"k.clib": "((defconstant K 2))\n"})
    return repo, commit_all(repo)


def refused_submodule(recipe, folder) -> None:
    with pytest.raises(RecipeError, match="is a git submodule") as error:
        verify.rebuild(recipe, 1)
    message = str(error.value)
    assert message.startswith(f"{folder} is a git submodule")
    assert "staunch-" not in message and "--allow-unpinned" not in message


def test_a_submodule_cannot_fall_through_to_a_later_include_folder(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo)
    (repo / "main.clsp").write_text("(mod (X) (include vendor/k.clib) (+ X K))\n")
    (repo / "inc" / "vendor").mkdir()
    (repo / "inc" / "vendor" / "k.clib").write_text("((defconstant K 1))\n")
    add_submodule(repo, "early/vendor", {"k.clib": "((defconstant K 2))\n"})
    head = commit_all(repo)
    refused_submodule(small_recipe(tmp_path, repo, commit=head), repo / "early" / "vendor")
    built = mod_hash(small_recipe(tmp_path, repo))     # control: unpinned reads the submodule's file
    assert built == mod_hash(small_recipe(tmp_path, repo, include=["early"]))
    assert built != mod_hash(small_recipe(tmp_path, repo, include=["inc"]))


@pytest.mark.parametrize("changes", [
    {"include": ["vendor/sub", "inc"]},                     # an include folder inside the submodule
    {"include": ["vendor", "inc"]},                         # the submodule folder itself
    {"source": "vendor/main.clsp", "include": ["inc"]},     # the source inside it
])
def test_a_recipe_path_in_a_submodule_is_refused(tmp_path, changes):
    repo = tmp_path / "repo"
    shadow_repo(repo)
    project = tmp_path / "project"
    (project / "sub").mkdir(parents=True)
    (project / "sub" / "README").write_text("a folder\n")
    (project / "main.clsp").write_text("(mod (X) (include k.clib) (+ X K))\n")
    git(project, "init", "-q")
    commit_all(project)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(project), "vendor")
    head = commit_all(repo)
    refused_submodule(small_recipe(tmp_path, repo, commit=head, **changes), repo / "vendor")
    assert verify.rebuild(small_recipe(tmp_path, repo, **changes), 1)      # control: unpinned


def test_a_submodule_the_recipe_does_not_reach_is_no_reason_to_refuse(tmp_path):
    plain = tmp_path / "plain"
    expected = mod_hash(small_recipe(tmp_path, plain, commit=shadow_repo(plain)))
    repo, head = submodule_repo(tmp_path, path="vendor")
    assert mod_hash(small_recipe(tmp_path, repo, commit=head)) == expected


def test_a_submodule_reached_through_a_symlink_is_refused(tmp_path):
    repo, head = submodule_repo(tmp_path, path="vendor")
    pinned = small_recipe(tmp_path, repo, commit=head)
    assert verify.rebuild(pinned, 1)                                       # control: no link yet
    (repo / "early" / "more").symlink_to("../vendor")
    refused_submodule(small_recipe(tmp_path, repo, commit=commit_all(repo)), repo / "vendor")


def test_a_submodule_beyond_a_subfolder_root_is_named_within_the_repository(tmp_path):
    repo = tmp_path / "repo"
    shadow_repo(repo / "sub")
    shutil.rmtree(repo / "sub" / ".git")
    git(repo, "init", "-q")
    add_submodule(repo, "vendor", {"k.clib": "((defconstant K 2))\n"})
    (repo / "sub" / "early" / "more").symlink_to("../../vendor")
    pinned = small_recipe(tmp_path, repo / "sub", commit=commit_all(repo))
    refused_submodule(pinned, "vendor in the repository")


def test_a_submodule_can_be_checked_as_its_own_project(tmp_path):
    repo, _ = submodule_repo(tmp_path, path="vendor", files={
        "main.clsp": "(mod (X) (include k.clib) (+ X K))\n", "k.clib": "((defconstant K 2))\n"})
    module = repo / "vendor"
    head = subprocess.run(["git", "-C", str(module), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()

    def status():
        return [subprocess.run(["git", "-C", str(folder), "status", "--porcelain"],
                               capture_output=True, text=True, check=True).stdout for folder in (repo, module)]

    before = status()
    pinned = small_recipe(tmp_path, module, commit=head, include=["."])
    built = verify.rebuild(pinned, TIMES)
    assert built.pinned
    assert [h.hex() for h in built.mod_hashes] == [mod_hash(small_recipe(tmp_path, module, include=["."]))]
    assert status() == before


@pytest.mark.parametrize("changes, message", [
    ({"source": "cat_puzzles/../cat_puzzles/cat_v2.clsp"}, r'source: .* has a "\.\." step'),
    ({"include": [".", "cat_puzzles/.."]}, r'include\[1\]: .* has a "\.\." step'),
    ({"source": "{root}/cat_puzzles/cat_v2.clsp"}, "source: .* is an absolute path"),
    ({"include": ["{root}"]}, r"include\[0\]: .* is an absolute path"),
])
def test_recipe_paths_are_plain_relative_paths(chia_copy, changes, message):
    """Each path here stays inside the checkout, so only the way it is written is wrong."""
    text = json.dumps(changes).replace("{root}", str(chia_copy))
    with pytest.raises(RecipeError, match=message):
        load(write_recipe(chia_copy, "cat_v2", **json.loads(text)))
    assert load(write_recipe(chia_copy, "cat_v2", source="./cat_puzzles/cat_v2.clsp"))     # control


def skip_inside_git(folder):
    """For tests that need a folder that is not a git checkout."""
    if subprocess.run(["git", "-C", str(folder), "rev-parse"], capture_output=True).returncode == 0:
        pytest.skip("the temporary folder is inside a git checkout")


def test_without_git_a_named_commit_is_refused_unless_allowed(chia_copy):
    r = load(write_recipe(chia_copy, "cat_v2", commit="0" * 40, repo="https://example.com/puzzles"))
    skip_inside_git(chia_copy)
    with pytest.raises(RecipeError, match="--allow-unpinned") as error:
        verify.preflight(r)
    assert "0" * 40 in str(error.value) and "https://example.com/puzzles" in str(error.value)
    assert any("not a git checkout" in w for w in verify.preflight(r, allow_unpinned=True))


# --- names that lead elsewhere ----------------------------------------------------

K1 = "((defconstant K 1))\n"


def source_including(*forms) -> str:
    return f"(mod (X) {' '.join(forms)} (+ X K))\n"


def named_repo(tmp_path, files):
    """A committed repository holding `files` (name: text); returns it and the commit."""
    repo = tmp_path / "repo"
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "init", "-q")
    return repo, commit_all(repo)


def refused_name(recipe, start) -> None:
    """A pinned build of `recipe` is refused, with a message that begins `start`."""
    with pytest.raises(RecipeError, match="in a pinned build every file must be named") as error:
        verify.rebuild(recipe, 1)
    message = str(error.value)
    assert message.startswith(start), message
    assert "staunch-" not in message and "--allow-unpinned" not in message


def test_an_absolute_include_is_refused_in_a_pinned_build(tmp_path):
    other = outside_file(tmp_path)
    source = f'(mod (X)\n  (include "{other}")\n  (+ X K))\n'
    repo, head = named_repo(tmp_path, {"main.clsp": source})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=[]),
                 f'{repo / "main.clsp"} line 2 includes "{other}": ')
    mod_hash(small_recipe(tmp_path, repo, include=[]), fenced=False)      # control: unpinned reads it


def test_an_include_with_a_dot_dot_step_is_refused_even_inside_the_repository(tmp_path):
    repo, head = named_repo(tmp_path, {"main.clsp": source_including('(include "../lib/k.clib")'),
                                       "inc/README": "searched\n", "lib/k.clib": K1})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["inc"]),
                 f'{repo / "main.clsp"} line 1 includes "../lib/k.clib": ')
    mod_hash(small_recipe(tmp_path, repo, include=["inc"]), fenced=False)


def test_a_dot_dot_include_cannot_fall_through_a_submodule(tmp_path):
    repo, _ = named_repo(tmp_path, {"main.clsp": source_including('(include "../vendor/k.clib")'),
                                    "a/inc/README": "a\n", "b/inc/README": "b\n", "b/vendor/k.clib": K1})
    add_submodule(repo, "a/vendor", {"k.clib": "((defconstant K 2))\n"})
    head = commit_all(repo)
    include = ["a/inc", "b/inc"]
    refused_name(small_recipe(tmp_path, repo, commit=head, include=include),
                 f'{repo / "main.clsp"} line 1 includes "../vendor/k.clib": ')
    built = mod_hash(small_recipe(tmp_path, repo, include=include), fenced=False)     # control: unpinned reads the submodule
    assert built != mod_hash(small_recipe(tmp_path, repo, include=["b/inc"]), fenced=False)


def test_a_name_in_a_file_included_by_an_included_file_is_refused(tmp_path):
    repo, head = named_repo(tmp_path, {
        "main.clsp": source_including("(include outer.clib)"), "inc/outer.clib": "((include inner.clib))\n",
        "inc/inner.clib": '(\n  (include "../lib/k.clib")\n)\n', "lib/k.clib": K1})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["inc"]),
                 f'{repo / "inc" / "inner.clib"} line 2 includes "../lib/k.clib": ')
    mod_hash(small_recipe(tmp_path, repo, include=["inc"]), fenced=False)


def test_every_include_folders_copy_of_a_name_is_read(tmp_path):
    repo, head = named_repo(tmp_path, {
        "main.clsp": source_including("(include m.clib)"), "one/m.clib": K1,
        "two/m.clib": '((include "../lib/k.clib"))\n', "lib/k.clib": K1})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["one", "two"]),
                 f'{repo / "two" / "m.clib"} line 1 includes')
    mod_hash(small_recipe(tmp_path, repo, commit=head, include=["one"]))     # control: the first copy is fine


@pytest.mark.parametrize("form, verb", [
    ('(embed-file K sexp "{}")', "embeds"),
    ('(embed-file K bin "{}")', "embeds"),
    ('(defconst K (_read "{}"))', 'uses "_read"'),
])
@pytest.mark.parametrize("name", ["absolute", "../data/five"])
def test_other_ways_of_reading_a_file_are_refused(tmp_path, form, verb, name):
    (tmp_path / "five").write_text("5")
    name = str(tmp_path / "five") if name == "absolute" else name
    repo, head = named_repo(tmp_path, {"main.clsp": source_including(form.format(name)),
                                       "inc/README": "searched\n", "data/five": "5"})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["inc"]),
                 f'{repo / "main.clsp"} line 1 {verb}')
    mod_hash(small_recipe(tmp_path, repo, include=["inc"]), fenced=False)     # control: unpinned reads it


def test_a_data_file_named_plainly_is_embedded_in_a_pinned_build(tmp_path):
    source = source_including("(embed-file K sexp five)")
    repo, head = named_repo(tmp_path, {"main.clsp": source, "inc/five": "5"})
    pinned = mod_hash(small_recipe(tmp_path, repo, commit=head, include=["inc"]))
    assert pinned == mod_hash(small_recipe(tmp_path, repo, include=["inc"]))


@pytest.mark.parametrize("source", [
    # a macro that works the name out
    '(mod (X) (include *standard-cl-21*)\n (defmac m () (qq (include (unquote (string-append "{}" "")))))\n'
    ' (m) (+ X K))\n',
    # an inline function that puts its argument where the name is
    '(mod (X)\n (defun-inline f (p) (mod () (include p) K))\n (+ X (f "{}")))\n',
])
def test_a_name_put_together_while_compiling_is_refused(tmp_path, source):
    other = outside_file(tmp_path)
    repo, head = named_repo(tmp_path, {"main.clsp": source.format(other), "inc/README": "searched\n"})
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["inc"]), f'{repo / "main.clsp"} line 2 has')
    mod_hash(small_recipe(tmp_path, repo, include=["inc"]), fenced=False)      # control: unpinned builds, reading the file


def test_a_commented_out_include_is_not_refused(tmp_path):
    def main(comment):
        return f'(mod (X)\n  {comment}(include "../lib/k.clib")\n  (include k.clib)\n  (+ X K))\n'
    repo, head = named_repo(tmp_path, {"main.clsp": main("; "), "inc/k.clib": K1, "lib/k.clib": K1})
    mod_hash(small_recipe(tmp_path, repo, commit=head, include=["inc"]))
    (repo / "main.clsp").write_text(main(""))
    head = commit_all(repo)
    refused_name(small_recipe(tmp_path, repo, commit=head, include=["inc"]),
                 f'{repo / "main.clsp"} line 2 includes')


@pytest.mark.parametrize("bad, message", [
    ({"staunch": 2}, "must be 1"),
    ({"surprise": 1}, "unknown fields"),
    ({"curry": [{"hash": "00"}]}, "32 bytes"),
    ({"curry": [{"int": "5"}]}, "JSON integer"),
    ({"curry": [{"any": False}]}, "any"),
    ({"curry": [{"int": 1, "bytes": "01"}]}, "exactly one key"),
    ({"curry": [{"bytes": 7}]}, "hex string"),
    ({"curry": [{"program": "ff01"}]}, "serialized program"),
    ({"curry": {"int": 1}}, "list of values"),
    ({"source": "../outside.clsp"}, "outside the checkout"),
    ({"include": ["/etc"]}, "outside the checkout"),
    ({"include": "."}, "list of folders"),
    ({"name": 5}, "must be a string"),
])
def test_recipe_errors(chia_copy, bad, message):
    with pytest.raises(RecipeError, match=message):
        load(write_recipe(chia_copy, "cat_v2", **bad))
