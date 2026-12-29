"""The file fence around each compile, tried with sources that attack it.

Every attack is also compiled unfenced, where it must succeed: otherwise a test
could pass because the source was wrong, not because the fence held.
"""
import json
import tempfile

import pytest

from staunch import _fence_child, build, verify
from staunch.recipe import load
from test_verify import commit_all, git

try:
    _fence_child.landlock_abi()
    NO_LANDLOCK = None
except (_fence_child.FenceError, OSError) as e:
    NO_LANDLOCK = str(e)

pytestmark = pytest.mark.usefixtures("native")     # test_box.py has the box's own tests
needs_landlock = pytest.mark.skipif(NO_LANDLOCK is not None, reason=f"Landlock is unavailable: {NO_LANDLOCK}")

HONEST = "(mod (X) (include k.clib) (+ X K))\n"
HONEST_CL23 = "(mod (X) (include *standard-cl-23*) (include k.clib) (+ X K))\n"
# File names and operators spelled in pieces, so that no reading of the text finds them.
RAW_READ = '(mod () (defmacro m () (list (concat "_re" "ad") "{path}")) (m))\n'
CL23_INCLUDE = '(mod () (include *standard-cl-23*) (defmac m () (list (concat "incl" "ude") "{path}")) (m) SECRET)\n'
WRITE = '(mod (X) (defconst K (_write "{path}" 1)) (+ X K))\n'
HINT = "can read only the project's own files"


@pytest.fixture
def box(tmp_path):
    """A source folder, an include folder, and a folder the compile has no business in."""
    for name in ("src", "inc", "outside"):
        (tmp_path / name).mkdir()
    (tmp_path / "inc" / "k.clib").write_text("((defconstant K 1))\n")
    (tmp_path / "outside" / "secret.clib").write_text("((defconstant SECRET 4242))\n")
    return tmp_path


def compile_text(box, text, *, fenced=True) -> bytes:
    source = box / "src" / "main.clsp"
    source.write_text(text)
    return build.compile_once(source, [box / "inc"], fenced=fenced)


def child_with(monkeypatch, definitions):
    """Replace functions in the child: `definitions` come after its own, before it runs."""
    start = 'if __name__ == "__main__":'
    assert build._CHILD.count(start) == 1
    monkeypatch.setattr(build, "_CHILD", build._CHILD.replace(start, f"{definitions}\n\n{start}"))


@needs_landlock
@pytest.mark.parametrize("text", [HONEST, HONEST_CL23], ids=["classic", "cl23"])
def test_an_honest_source_compiles_to_the_same_bytes(box, text):
    assert compile_text(box, text) == compile_text(box, text, fenced=False)


@needs_landlock
@pytest.mark.parametrize("attack", [RAW_READ, CL23_INCLUDE], ids=["_read", "cl23 include"])
def test_a_read_outside_is_refused(box, attack):
    text = attack.format(path=box / "outside" / "secret.clib")
    with pytest.raises(build.BuildError, match=HINT) as error:
        compile_text(box, text)
    assert not isinstance(error.value, build.FenceUnavailable)
    assert compile_text(box, text, fenced=False)       # control


@needs_landlock
@pytest.mark.parametrize("target", ["outside/new", "outside/secret.clib", "inc/k.clib", "src/main.clsp"],
                         ids=["a new file", "an existing file", "an include file", "the source"])
def test_a_write_is_refused(box, target):
    path = box / target
    text = WRITE.format(path=path)
    (box / "src" / "main.clsp").write_text(text)

    def content():
        return path.read_bytes() if path.exists() else None

    before = content()
    with pytest.raises(build.BuildError, match=HINT):
        compile_text(box, text)
    assert content() == before
    assert compile_text(box, text, fenced=False)       # control
    assert content() != before


@needs_landlock
def test_a_write_beside_the_scratch_folder_is_refused(box):
    text = WRITE.format(path="../canary")
    with pytest.raises(build.BuildError, match=r"\.\./canary"):
        compile_text(box, text)
    assert compile_text(box, text, fenced=False)       # control


@needs_landlock
def test_an_include_folder_that_holds_the_canary_still_compiles(box):
    source = box / "src" / "main.clsp"
    source.write_text(HONEST)
    assert build.compile_once(source, [box / "inc", tempfile.gettempdir()])


@needs_landlock
@pytest.mark.parametrize("stream", [1, 2], ids=["stdout", "stderr"])
def test_what_a_source_writes_to_the_pipes_is_not_taken_as_the_result(box, stream):
    text = f'(mod (X) (defconst K (_write "/proc/self/fd/{stream}" "FenceError: ff01")) (+ X K))\n'
    assert compile_text(box, text) == compile_text(box, text, fenced=False)


@needs_landlock
def test_a_source_cannot_claim_that_there_is_no_fence(box):
    text = ('(mod (X) (defconst K (_write "/proc/self/fd/2" "no Landlock")) '
            '(defconst J (_write "../canary" 1)) (+ X K J))\n')
    with pytest.raises(build.BuildError) as error:
        compile_text(box, text)
    assert not isinstance(error.value, build.FenceUnavailable)


def test_a_fence_that_cannot_be_put_up_stops_the_compile(box, monkeypatch):
    child_with(monkeypatch, 'def landlock_abi():\n    raise FenceError("no Landlock here")')
    with pytest.raises(build.FenceUnavailable, match="no Landlock here.*--unfenced"):
        compile_text(box, HONEST)
    assert compile_text(box, HONEST, fenced=False)


@needs_landlock
def test_a_fence_that_does_nothing_is_caught(box, monkeypatch):
    child_with(monkeypatch, "def restrict(read, write):\n    return 1")
    with pytest.raises(build.FenceUnavailable, match="a write outside the scratch folder was not refused"):
        compile_text(box, HONEST)


@needs_landlock
def test_a_fence_that_lets_everything_be_read_is_caught(box, monkeypatch):
    child_with(monkeypatch, 'real_restrict = restrict\n'
                            'def restrict(read, write):\n    return real_restrict([*read, "/"], write)')
    with pytest.raises(build.FenceUnavailable, match="a read outside the allowed folders was not refused"):
        compile_text(box, HONEST)


def test_a_compiler_that_cannot_be_imported_is_not_blamed_on_the_fence(box, monkeypatch):
    monkeypatch.setattr(build, "_CHILD", 'import sys\nsys.modules["clvm_tools_rs"] = None\n' + build._CHILD)
    with pytest.raises(build.BuildError, match="compiler could not be imported") as error:
        compile_text(box, HONEST)
    assert not isinstance(error.value, build.FenceUnavailable)


@needs_landlock
def test_a_compiler_that_crashes_is_reported(box):
    with pytest.raises(build.BuildError, match="killed by signal SIG"):
        compile_text(box, "(mod () (include *standard-cl-23*) (defmac m () (m)) (m))\n")


@needs_landlock
def test_an_error_that_is_not_about_files_has_no_hint(box):
    with pytest.raises(build.BuildError) as error:
        compile_text(box, "(mod (X) X\n")
    assert HINT not in str(error.value)


# --- through a recipe ----------------------------------------------------------

def recipe_for(box, text, *, pinned):
    """A recipe for `text`; when `pinned`, one naming a commit of it."""
    repo = box / "repo"
    repo.mkdir()
    (repo / "main.clsp").write_text(text)
    commit = {}
    if pinned:
        git(repo, "init", "-q")
        commit = {"commit": commit_all(repo)}
    path = box / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp",
                                "compiler": f"clvm_tools_rs {build.compiler_version()}", **commit}))
    return load(path, root=repo)


@needs_landlock
@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
def test_a_rebuild_is_fenced(box, pinned):
    recipe = recipe_for(box, WRITE.format(path=box / "outside" / "new"), pinned=pinned)
    if pinned:      # the text scan lets `_write` by: only the fence stops it
        assert verify.preflight(recipe) == []
    with pytest.raises(build.BuildError, match=HINT):
        verify.rebuild(recipe, 1)
    assert not (box / "outside" / "new").exists()
    built = verify.rebuild(recipe, 1, fenced=False)
    assert (box / "outside" / "new").exists()
    assert built.pinned == pinned and not built.fenced
    assert any("not fenced" in w for w in built.warnings)


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
def test_a_rebuild_keeps_the_reason_there_is_no_fence(box, monkeypatch, pinned):
    child_with(monkeypatch, 'def fence(read, write, canary):\n    raise FenceError(f"cannot allow {read[0]}")')
    recipe = recipe_for(box, "(mod (X) X)\n", pinned=pinned)
    with pytest.raises(build.FenceUnavailable) as error:
        verify.rebuild(recipe, 1)
    assert f"cannot allow {box / 'repo' / 'main.clsp'}" in str(error.value)     # not the scratch copy


# --- reading the project's own files --------------------------------------------

def rebuilt(recipe, *, fenced=True) -> list[bytes]:
    return verify.rebuild(recipe, 2, fenced=fenced).mod_hashes


def fall_through(box, text, target, *, pinned):
    """`inc1/k.clib` links to `target`; a different `inc2/k.clib` is searched after it."""
    repo = box / "repo"
    for name in ("inc1", "inc2", "real"):
        (repo / name).mkdir(parents=True)
    (repo / "main.clsp").write_text(text)
    (repo / "real" / "k.clib").write_text("((defconstant K 1))\n")
    (repo / "inc1" / "k.clib").symlink_to(target)
    (repo / "inc2" / "k.clib").write_text("((defconstant K 2))\n")
    commit = {}
    if pinned:
        git(repo, "init", "-q")
        commit = {"commit": commit_all(repo)}
    path = box / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp", "include": ["inc1", "inc2"],
                                "compiler": f"clvm_tools_rs {build.compiler_version()}", **commit}))
    return load(path, root=repo)


@needs_landlock
@pytest.mark.parametrize("text", [HONEST, HONEST_CL23], ids=["classic", "cl23"])
@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
def test_a_link_to_the_projects_own_file_does_not_fall_through(box, pinned, text):
    recipe = fall_through(box, text, "../real/k.clib", pinned=pinned)
    fenced = rebuilt(recipe)
    assert fenced == rebuilt(recipe, fenced=False)
    (box / "repo" / "inc1" / "k.clib").unlink()      # control: the later folder's file is another program
    if not pinned:
        assert rebuilt(recipe) != fenced


@needs_landlock
@pytest.mark.parametrize("text", [HONEST, HONEST_CL23], ids=["classic", "cl23"])
def test_an_unpinned_link_out_of_the_root_is_refused_when_fenced(box, text):
    (box / "outside" / "k.clib").write_text("((defconstant K 3))\n")
    recipe = fall_through(box, text, "../../outside/k.clib", pinned=False)
    with pytest.raises(verify.RecipeError, match="could silently use another file.*--unfenced") as error:
        verify.rebuild(recipe, 1)
    assert str(box / "repo" / "inc1" / "k.clib") in str(error.value)
    followed = rebuilt(recipe, fenced=False)
    (box / "repo" / "inc1" / "k.clib").unlink()      # control: not the later folder's file
    assert followed != rebuilt(recipe, fenced=False)


@needs_landlock
def test_the_readable_folder_cannot_be_written(box):
    path = box / "outside" / "secret.clib"
    source = box / "src" / "main.clsp"
    source.write_text(WRITE.format(path=path))
    before = path.read_bytes()
    with pytest.raises(build.BuildError, match=HINT):
        build.compile_once(source, [box / "inc"], readable=box / "outside")
    assert path.read_bytes() == before
    assert build.compile_once(source, [box / "inc"], readable=box / "outside", fenced=False)     # control
    assert path.read_bytes() != before


@needs_landlock
def test_a_read_outside_the_readable_folder_is_refused(box):
    (box / "more").mkdir()
    source = box / "src" / "main.clsp"
    source.write_text(RAW_READ.format(path=box / "outside" / "secret.clib"))
    with pytest.raises(build.BuildError, match=HINT):
        build.compile_once(source, [box / "inc"], readable=box / "more")
    assert build.compile_once(source, [box / "inc"], readable=box / "outside")     # control


# --- unpinned builds: names that could be swapped without an error ---------------

def project(box, text, *, include, files, links=()):
    """An unpinned recipe for `text`; `files` and `links` are named from its root."""
    repo = box / "repo"
    repo.mkdir(exist_ok=True)
    (repo / "main.clsp").write_text(text)
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content)
    for name, target in dict(links).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).symlink_to(target)
    path = box / "recipe.json"
    path.write_text(json.dumps({"staunch": 1, "source": "main.clsp", "include": include,
                                "compiler": f"clvm_tools_rs {build.compiler_version()}"}))
    return load(path, root=repo)


def including(name, *, cl23):
    dialect = "(include *standard-cl-23*) " if cl23 else ""
    return f'(mod (X) {dialect}(include "{name}") (+ X K))\n'


def refused(recipe, match):
    """A fenced build is refused for `match`; an unfenced one builds."""
    with pytest.raises(verify.RecipeError, match=match) as error:
        verify.rebuild(recipe, 1)
    assert "could silently use another file" in str(error.value) and "--unfenced" in str(error.value)
    assert rebuilt(recipe, fenced=False)      # control
    return str(error.value)


K3 = "((defconstant K 3))\n"


@needs_landlock
@pytest.mark.parametrize("cl23", [False, True], ids=["classic", "cl23"])
def test_a_link_out_of_the_root_beside_an_include_folder_is_not_fallen_past(box, cl23):
    (box / "outside" / "k.clib").write_text(K3)
    recipe = project(box, including("../vendor/k.clib", cl23=cl23), include=["a/inc", "b/inc"],
                     files={"a/inc/x.clib": "()\n", "b/inc/x.clib": "()\n", "b/vendor/k.clib": K3.replace("3", "2")},
                     links={"a/vendor": box / "outside"})
    said = refused(recipe, r'line 1 includes "\.\./vendor/k\.clib"')
    assert str(box / "repo" / "main.clsp") in said


@needs_landlock
@pytest.mark.parametrize("cl23", [False, True], ids=["classic", "cl23"])
def test_a_name_that_leaves_the_root_from_one_include_folder_is_not_found_from_the_next(box, cl23):
    (box / "k.clib").write_text(K3)       # where "../../k.clib" leads from inc1: beside the root
    recipe = project(box, including("../../k.clib", cl23=cl23), include=["inc1", "deep/er/inc2"],
                     files={"inc1/x.clib": "()\n", "deep/er/inc2/x.clib": "()\n",
                            "deep/k.clib": K3.replace("3", "2")})
    refused(recipe, r'includes "\.\./\.\./k\.clib"')


@needs_landlock
def test_a_name_that_climbs_back_in_from_the_compilers_own_folder_is_refused(box):
    # From a/inc the name goes through a link out of the root; from the scratch cwd it lands on the root's k.clib.
    (box / "outside" / "root").mkdir()
    (box / "outside" / "root" / "k.clib").write_text(K3)
    recipe = project(box, including(f"../../{box.name}/root/k.clib", cl23=False), include=["a/inc"],
                     files={"a/inc/x.clib": "()\n"})
    repo = box / "repo"
    repo.rename(box / "root")
    (box / "root" / box.name).symlink_to(box / "outside")
    (box / "root" / "k.clib").write_text(K3.replace("3", "2"))
    refused(load(box / "recipe.json", root=box / "root"), "includes")


@needs_landlock
def test_one_include_folder_ignores_an_unrelated_link_out_of_the_root(box):
    recipe = project(box, including("k.clib", cl23=False), include=["."], files={"k.clib": K3},
                     links={".venv/bin/python": box / "outside" / "secret.clib"})
    assert rebuilt(recipe) == rebuilt(recipe, fenced=False)


@needs_landlock
@pytest.mark.parametrize("cl23", [False, True], ids=["classic", "cl23"])
def test_one_include_folder_with_a_needed_link_out_is_a_compile_error(box, cl23):
    (box / "outside" / "k.clib").write_text(K3)
    recipe = project(box, including("k.clib", cl23=cl23), include=["inc"], files={},
                     links={"inc/k.clib": box / "outside" / "k.clib"})
    with pytest.raises(build.BuildError, match=HINT):
        verify.rebuild(recipe, 1)
    assert rebuilt(recipe, fenced=False)      # control


@needs_landlock
@pytest.mark.parametrize("cl23", [False, True], ids=["classic", "cl23"])
def test_an_in_project_parent_name_is_refused_with_one_include_folder(box, cl23):
    recipe = project(box, including("../k.clib", cl23=cl23), include=["inc"],
                     files={"inc/x.clib": "()\n", "k.clib": K3})
    refused(recipe, r'includes "\.\./k\.clib"')
