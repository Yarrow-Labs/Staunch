"""Compare a rebuilt source with a puzzle from the chain.

The steps, in order:

1. `preflight`: refuse a recipe this machine cannot follow exactly (wrong
   compiler version, wrong commit, uncommitted changes, missing files).
2. `rebuild`: compile the source many times (a pinned recipe from a fresh export
   of its commit, not the working tree); each distinct program is a
   *variant*. Its *mod hash* is its tree hash, after any `precurry` values.
   A check that finds no match compiles many more times before it says so
   (`_compile_and_compare`), because a rare variant is easy to miss. The compiles
   run in the sealed box (`box`), or with the installed compiler (`build`).
3. `verify_puzzle`: search the puzzle for the recipe's code. The search starts
   with the whole puzzle and goes breadth-first through every program curried
   into it, so it finds the code at any depth, inside wrappers Staunch has never
   heard of. A program curried in several steps is read with every step, so
   code curried twice is found too. Every place is compared with every
   variant; the best answer wins, and of equal answers the shallowest.
   `verify_hash`: the same, for a bare puzzle hash, which cannot be searched.

Every comparison is by tree hash, so a value known only by its hash checks
exactly like one given in full.
"""
from __future__ import annotations

import collections
import os
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from functools import partial
from pathlib import Path
from typing import NamedTuple

from clvm import SExp

from . import box, build, program, scan
from .layers import Layer, name_of, peel
from .recipe import Recipe, RecipeError


class Result(IntEnum):
    """The answer, from worst to best. A higher value is a stronger match."""
    NO_MATCH = 0        # the recipe's code is nowhere in the puzzle
    VALUES_DIFFER = 1   # the recipe's code, with different curried values
    CODE_MATCH = 2      # the recipe's code; the recipe pins no values to check
    MATCH = 3           # the recipe's code, with every value the recipe pins

    @property
    def ok(self) -> bool:
        return self >= Result.CODE_MATCH

    @property
    def label(self) -> str:
        return self.name.lower().replace("_", "-")


@dataclass
class Build:
    variants: list[build.Variant]
    mod_hashes: list[bytes]          # one per variant, same order
    warnings: list[str]
    pinned: bool                     # the commit check passed
    fenced: bool                     # the compiles could read only the project's own files
    sealed: bool                     # they ran in the sealed box, not with the installed compiler

    @property
    def compiles(self) -> int:
        return sum(v.count for v in self.variants)


@dataclass
class Report:
    recipe: str
    build: Build
    result: Result = Result.NO_MATCH
    layers: list[Layer] = field(default_factory=list)   # standard layers; empty for a bare hash
    location: list[str] | None = None   # where the code was found: [] is the whole puzzle
    variant: int | None = None       # index of the variant that matched
    details: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    commit: str | None = None        # the commit the recipe names

    def as_dict(self) -> dict:
        return {
            "recipe": self.recipe,
            "commit": {"named": self.commit, "verified": self.build.pinned},
            "result": self.result.label,
            "fenced": self.build.fenced,
            "sealed": self.build.sealed,
            "found_at": None if self.location is None else (" > ".join(self.location) or "the whole puzzle"),
            "variant": self.variant,
            "details": self.details,
            "warnings": self.warnings,
            "layers": [{"name": l.name, "hash": l.hash.hex(), **l.facts} for l in self.layers],
            "variants": [{"mod_hash": h.hex(), "compiles": v.count, "of": self.build.compiles}
                         for h, v in zip(self.build.mod_hashes, self.build.variants)],
        }


# The most compiles a check makes before it answers "no match". A source seen to give more than one
# program gets the higher limit, since it is the kind that may have another still unseen.
MAX_COMPILES = 128
MAX_COMPILES_UNSTABLE = 512
ROUND = 16      # the fewest compiles in each extra round


# --- 1. preflight ----------------------------------------------------------------

def _git(root, *args, env=None) -> subprocess.CompletedProcess:
    """Run git in `root`, ignoring replace refs.

    A `git replace` ref swaps one object for another while HEAD still shows the
    same commit, so what was read would not be what the commit holds.
    """
    env = {**(os.environ if env is None else env), "GIT_NO_REPLACE_OBJECTS": "1"}
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          errors="surrogateescape", env=env)      # a file name need not be valid text


def goes_in_box(recipe: Recipe, *, sealed: bool = True, fenced: bool = True) -> bool:
    """Whether the recipe compiles in the sealed box: unless told otherwise, if it names the box's compiler.

    `sealed=False` is --fence-only. `fenced=False` is --unfenced, which leaves out the box as well.
    """
    return sealed and fenced and recipe.compiler.split() == [build.COMPILER, box.VERSION]


def preflight(recipe: Recipe, *, allow_unpinned: bool = False, sealed: bool = True, fenced: bool = True) -> list[str]:
    """Raise RecipeError if the recipe cannot be followed exactly; return warnings.

    `allow_unpinned` lets a recipe that names a commit be built from a folder
    that is not a git checkout, with a warning.
    """
    in_box = goes_in_box(recipe, sealed=sealed, fenced=fenced)
    return _preflight(recipe, allow_unpinned=allow_unpinned, in_box=in_box)[0]


def _unchecked(recipe: Recipe, git_said: str) -> str:
    """Why a folder git cannot read is refused, and what to do.

    git's own words are quoted, because it also fails in a real checkout it
    will not read: one with no commits, or one owned by another user.
    """
    source = f" from {recipe.repo}" if recipe.repo else ""
    return (f"the recipe names commit {recipe.commit}; {recipe.root} is not a git checkout, so the commit "
            f"cannot be checked. Clone the source with git{source} and check that commit out, "
            f"or pass --allow-unpinned to build the files as they are. git said: {(git_said.strip() or '(nothing)').splitlines()[0]}")


def _preflight(recipe: Recipe, *, allow_unpinned: bool, in_box: bool) -> tuple[list[str], bool]:
    """`preflight`, also saying whether the checkout passed the commit check."""
    try:
        package, version = recipe.compiler.split()
    except ValueError:
        raise RecipeError(f"\"compiler\" must read \"{build.COMPILER} <version>\", not {recipe.compiler!r}") from None
    if package != build.COMPILER:
        raise RecipeError(f"Staunch builds with {build.COMPILER} only; the recipe asks for {package}")
    # The box brings its own compiler, so there the installed one does not matter.
    if not in_box and (have := build.compiler_version()) != version:
        raise RecipeError(f"the recipe needs {package} {version}; this machine has {have}. "
                          f"Install the right one: pip install {package}=={version}")
    files = [recipe.source, *recipe.include]
    for path in files:
        if not path.exists():
            raise RecipeError(f"not found: {path}")

    if not recipe.commit:
        return ["the recipe names no commit, so which version of the source was checked is not pinned"], False
    head = _git(recipe.root, "rev-parse", "HEAD")
    if head.returncode != 0:
        if not allow_unpinned:
            raise RecipeError(_unchecked(recipe, head.stderr))
        return [f"the commit was not checked: {recipe.root} is not a git checkout"], False
    if head.stdout.strip() != recipe.commit:
        raise RecipeError(f"the checkout is at {head.stdout.strip()}; the recipe names {recipe.commit}. "
                          f"Run: git -C {recipe.root} checkout {recipe.commit}")
    if dirty := _changes(recipe.root, files):
        raise RecipeError(f"the recipe's files have uncommitted changes:\n{dirty}")
    return [], True


def _changes(root: Path, files: list[Path]) -> str:
    """What `git status` reports for `files`; RecipeError if it cannot say.

    Each path is asked about as written and, if a symlink makes it different,
    where it leads: a swapped link shows at the first, an edit at the second.
    """
    paths = dict.fromkeys([*files, *(path.resolve() for path in files)])     # no repeats, order kept
    done = _git(root, "status", "--porcelain", "--", *map(str, paths))
    if done.returncode != 0:
        said = (done.stderr.strip() or "(nothing)").splitlines()[0]
        raise RecipeError(f"the working tree could not be checked for uncommitted changes. git said: {said}")
    return done.stdout.strip()


# --- 2. rebuild ------------------------------------------------------------------

def _git_output(root, *args, env=None) -> str:
    """Run git and return its output; raise RecipeError with git's message if it fails."""
    done = _git(root, *args, env=env)
    if done.returncode != 0:
        raise RecipeError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.removesuffix("\n")


@contextmanager
def _export(recipe: Recipe):
    """The commit's own files in a scratch folder.

    Yields the exported tree, the folder in it standing in for the root, and
    the folders in it that stand where the commit has a git submodule. Those
    are empty: a submodule's files belong to another repository.

    The working tree can differ from the commit in ways `git status` does not
    show (ignored files, assume-unchanged), so it is not what gets compiled.
    A temporary index leaves the repository's own index and files alone.
    """
    top = _git_output(recipe.root, "rev-parse", "--show-toplevel")
    prefix = _git_output(recipe.root, "rev-parse", "--show-prefix")
    with tempfile.TemporaryDirectory(prefix="staunch-") as scratch:
        scratch = Path(scratch).resolve()
        env = {**os.environ, "GIT_INDEX_FILE": str(scratch / "index")}
        _git_output(top, "read-tree", recipe.commit, env=env)
        _git_output(top, "checkout-index", "--all", f"--prefix={scratch}/tree/", env=env)
        entries = _git_output(top, "ls-files", "--stage", "-z", env=env).split("\0")
        submodules = [scratch / "tree" / entry.split("\t", 1)[1]
                      for entry in entries if entry.startswith("160000 ")]
        yield scratch / "tree", scratch / "tree" / prefix, submodules


def _unreadable(tree: Path, starts: list[Path], submodules: list[Path]) -> tuple[Path | None, Path | None]:
    """What stops reading `starts` from being reading the commit's own files.

    Returns (link, None) for a path by which reading would leave `tree`: a start
    that resolves outside it, or a symlink in or under a start that does.
    Returns (None, submodule) for a submodule folder that a start, or anything
    in or under one, is or leads into. Otherwise (None, None).

    Links that stay inside are followed, each folder once, so a link cycle ends.
    """
    def inside(path) -> Path | None:
        real = Path(os.path.realpath(path))     # unlike resolve(), never raises on a link loop
        return real if real.is_relative_to(tree) else None

    folders = []
    for start in starts:
        if (real := inside(start)) is None:
            return start, None
        folders.append(real)
    walked = set()
    while folders:
        folder = folders.pop()      # or a file: a start, or where a link leads
        for submodule in submodules:
            if folder.is_relative_to(submodule):
                return None, submodule
        if folder in walked or not folder.is_dir():
            continue
        walked.add(folder)
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if entry.is_symlink():
                    if (real := inside(entry.path)) is None:
                        return Path(entry.path), None
                    folders.append(real)
                elif entry.is_dir():
                    folders.append(Path(entry.path))
    return None, None


@contextmanager
def _opened(root: Path, source: Path, include: list[Path], *, in_box: bool, fenced: bool, timeout: float, memory: int):
    """Yield a function that compiles `source` `times` times; compiles may read what is under `root`.

    In the box, one server lasts as long as the context.
    """
    if in_box:
        with box.opened(root, source, include, timeout=timeout, memory=memory) as compile_times:
            yield compile_times
    else:
        yield partial(build.compile_many, source, include, readable=root, fenced=fenced, timeout=timeout)


@contextmanager
def _commit_compiler(recipe: Recipe, **how):
    """Export the recipe's commit and check it; yield a function that compiles it `times` times.

    Every call compiles the same exported files, which last as long as the context.
    `how` is for `_opened`.
    """
    with _export(recipe) as (tree, root, submodules):
        paths = [recipe.source, *recipe.include]
        source, *include = copies = [root / path.relative_to(recipe.root) for path in paths]

        def real_name(copy: Path) -> str:
            """A path in the export, as the user knows it."""
            if copy.is_relative_to(root):
                return str(recipe.root / copy.relative_to(root))
            return f"{copy.relative_to(tree)} in the repository"

        # Both before the existence check: either may look like a missing file.
        link, submodule = _unreadable(tree, copies, submodules)
        if link:
            raise RecipeError(f"{real_name(link)} is a symlink leading outside the files of commit {recipe.commit}, "
                              "or lies under one; a pinned build cannot follow it")
        if submodule:
            raise RecipeError(f"{real_name(submodule)} is a git submodule: a separate project nested in this one, "
                              "which a pinned build does not read. Staunch checks one project at a time. To check "
                              "code that lives in the submodule, point --root at it and use a recipe that names "
                              "that project's own commit")
        for path, copy in zip(paths, copies):
            if not copy.exists():
                raise RecipeError(f"{path} is not in commit {recipe.commit}")
        if found := scan.find(source, include):
            raise RecipeError(f"{real_name(found.path)} line {found.line} {found.what}: in a pinned build every "
                              "file must be named by a plain path inside the include folders, without \"..\" or an "
                              "absolute path, because other names can lead outside the commit's own files")

        try:
            with _opened(tree, source, include, **how) as compile_times:
                yield compile_times
        except build.BuildError as e:   # name the real files, not the scratch copies
            raise type(e)(str(e).replace(str(root), str(recipe.root))) from None


def _refuse_silent_substitutes(recipe: Recipe, *, in_box: bool) -> None:
    """Refuse an unpinned source that a fenced compile could misread without an error.

    The compiler takes a file it may not open as missing and looks further: in a
    later include folder, then from its own working folder, where ".." steps can
    lead back into the project. So the fence alone can swap one file for another.
    With several include folders a symlink out of the root does this to a plain
    name; with one, a plain name has nowhere else to go.

    The box itself stops at a file it refuses. There this is a second lock, and
    says what is wrong before anything is compiled.
    """
    if in_box:
        kind, risk = "sealed", "could be stopped at a file the box does not hold"
        trust = "If you trust this source, --unfenced uses the installed compiler, with neither box nor fence"
    else:
        kind, risk = "fenced", "could silently use another file in its place"
        trust = "If you trust this source, --unfenced compiles without the fence"
    if len({os.path.realpath(folder) for folder in recipe.include}) > 1:
        link, _ = _unreadable(recipe.root.resolve(), [recipe.source, *recipe.include], [])
        if link:
            raise RecipeError(f"{link} is a symlink leading outside {recipe.root}, or lies under one; a {kind} "
                              f"compile cannot follow it, and {risk}. {trust}")
    if found := scan.find(recipe.source, recipe.include):
        raise RecipeError(f"{found.path} line {found.line} {found.what}: in a {kind} build every file must be named "
                          f"by a plain path inside the include folders, without \"..\" or an absolute path, "
                          f"because otherwise a {kind} compile {risk}. {trust}")


@contextmanager
def _compiler(recipe: Recipe, *, allow_unpinned: bool, sealed: bool, fenced: bool, timeout: float, memory: int):
    """Check the recipe once; yield (compile, describe).

    `compile(times)` compiles the source `times` times and returns the variants.
    `describe(variants)` gives the `Build` for them.
    """
    in_box = goes_in_box(recipe, sealed=sealed, fenced=fenced)
    how = {"in_box": in_box, "fenced": fenced, "timeout": timeout, "memory": memory}
    warnings, pinned = _preflight(recipe, allow_unpinned=allow_unpinned, in_box=in_box)
    if fenced and not pinned:
        _refuse_silent_substitutes(recipe, in_box=in_box)
    with (_commit_compiler(recipe, **how) if pinned
          else _opened(recipe.root, recipe.source, recipe.include, **how)) as compile_times:
        yield compile_times, partial(_built, recipe, warnings=warnings, pinned=pinned, fenced=fenced, sealed=in_box)


def _built(recipe: Recipe, variants: list[build.Variant], *, warnings: list[str], pinned: bool, fenced: bool,
           sealed: bool) -> Build:
    """The `Build` for every compile made so far."""
    warnings = list(warnings)
    precurry = [v.hash for v in recipe.precurry]
    mod_hashes = []
    for variant in variants:
        code_hash = program.tree_hash(program.from_bytes(variant.program))
        mod_hashes.append(program.curried_hash(code_hash, precurry) if precurry else code_hash)
    built = Build(variants, mod_hashes, warnings, pinned, fenced, sealed)
    if len(variants) > 1:
        counts = ", ".join(f"{h.hex()[:12]}… ({v.count} of {built.compiles})" for h, v in zip(mod_hashes, variants))
        warnings.append(f"this source is unstable: {built.compiles} compiles gave {len(variants)} different "
                        f"programs: {counts}")
    if not fenced:
        warnings.append("the compile was not fenced, so the source could read and write files on this machine")
    return built


def rebuild(recipe: Recipe, times: int = 16, *, allow_unpinned: bool = False, fenced: bool = True,
            timeout: float = build.COMPILE_SECONDS, sealed: bool = True, memory: int = box.MEMORY_MB) -> Build:
    """Compile the source `times` times. For `sealed` and `fenced`, see `goes_in_box`.

    `timeout` (seconds) and `memory` (MB, in the box only) limit each compile.
    """
    with _compiler(recipe, allow_unpinned=allow_unpinned, sealed=sealed, fenced=fenced, timeout=timeout,
                   memory=memory) as (compile_times, describe):
        return describe(compile_times(times))


def _merge(old: list[build.Variant], new: list[build.Variant]) -> list[build.Variant]:
    """The variants of both sets of compiles together, most common first."""
    counts = collections.Counter()
    for variant in [*old, *new]:
        counts[variant.program] += variant.count
    return [build.Variant(p, n) for p, n in counts.most_common()]


class _Found(NamedTuple):
    """The best answer a comparison gave."""
    result: Result = Result.NO_MATCH
    location: list[str] | None = None
    mod_hash: bytes | None = None       # of the variant that matched
    details: tuple[str, ...] | list[str] = ()


def _compile_and_compare(recipe: Recipe, times: int, compare: Callable[[list[bytes]], _Found], *,
                         again: bool = True, most: int | None, on_more: Callable[[int, int], None] | None,
                         **how) -> tuple[Build, _Found]:
    """Compile and compare, `times` times and then in further rounds, until something matches or a limit is reached.

    `compare` is given the mod hashes not seen before. `again=False` stops after
    one round. `most` replaces both limits. `on_more(done, limit)` is called when
    a second round starts, and again if the limit then goes up. `how` is for `_compiler`.
    """
    with _compiler(recipe, **how) as (compile_times, describe):
        variants = compile_times(times)
        seen: set[bytes] = set()
        said = None         # the limit last given to `on_more`
        while True:
            built = describe(variants)
            if new := [h for h in built.mod_hashes if h not in seen]:
                found = compare(new)
                if found.result != Result.NO_MATCH:
                    break
                seen.update(new)
            limit = most
            if limit is None:
                limit = MAX_COMPILES_UNSTABLE if len(variants) > 1 else MAX_COMPILES
            if not again or built.compiles >= limit:
                break
            if on_more and limit != said:
                on_more(built.compiles, limit)
                said = limit
            # At least ROUND at a time, so that a small `times` does not run them one by one.
            variants = _merge(variants, compile_times(min(max(times, ROUND), limit - built.compiles)))
    return built, found


# --- 3. compare ------------------------------------------------------------------

def _describe(value: SExp) -> str:
    if value.listp():
        return f"a program with tree hash {program.tree_hash(value).hex()}"
    return f"atom {value.as_atom().hex() or '(empty)'}"


def _compare_values(recipe: Recipe, values: list[SExp]) -> tuple[Result, list[str]]:
    """The code matched; now the curried values."""
    if recipe.curry is None:
        return Result.CODE_MATCH, [f"curried value {i}: {_describe(v)}" for i, v in enumerate(values)]
    if len(values) != len(recipe.curry):
        return Result.VALUES_DIFFER, [f"the puzzle has {len(values)} curried values; the recipe expects {len(recipe.curry)}"]
    details, differ = [], False
    for i, (want, have) in enumerate(zip(recipe.curry, values)):
        if not want.pinned:
            details.append(f"curried value {i}: {_describe(have)} (left open by the recipe)")
        elif want.hash == program.tree_hash(have):
            details.append(f"curried value {i}: matches ({want.described})")
        else:
            differ = True
            details.append(f"curried value {i}: DIFFERS. The recipe has {want.described}; "
                           f"the puzzle has {_describe(have)}")
    return (Result.VALUES_DIFFER if differ else Result.MATCH), details


def _compare_place(recipe: Recipe, readings: list[tuple[bytes, list[SExp]]],
                   mod_hash: bytes) -> tuple[Result, list[str]]:
    """Is this place the code with mod hash `mod_hash`, and with which values?

    `readings` are the place's `program.uncurry_steps`, each with its code's tree
    hash: the place itself, then one curry step removed, then two, and so on.
    """
    for steps, (code_hash, values) in enumerate(readings):
        if code_hash != mod_hash:
            continue
        if steps == 0:                                  # the code, with nothing curried
            if recipe.curry:
                return Result.VALUES_DIFFER, ["the code matches, with nothing curried; the recipe expects values"]
            return (Result.CODE_MATCH if recipe.curry is None else Result.MATCH), ["the code matches, with nothing curried"]
        result, details = _compare_values(recipe, values)
        if steps > 1:
            details.insert(0, f"the values were curried in {steps} steps; "
                              "they are numbered in the order the code receives them")
        return result, details
    return Result.NO_MATCH, []


MAX_PLACES = 10_000   # bounds the search on a pathological puzzle


def _places(puzzle: SExp):
    """Every program in `puzzle` that could be the recipe's code, shallowest first.

    Yields (location, readings): `readings` are the program's
    `program.uncurry_steps`, each with its code's tree hash. The location names
    each step down, for example
    ["singleton v1_1, curried value 1", "NFT state layer, curried value 3"].
    Every curried value that is itself a program (a pair) is entered, from every
    curry step, outermost step first, and is named by the step it came from; an
    atom cannot be a puzzle's code.
    """
    queue = [(puzzle, [])]
    for here, location in queue:            # the list grows as we go: breadth-first
        readings = [(program.tree_hash(code), values) for code, values in program.uncurry_steps(here)]
        yield location, readings
        for (code_hash, values), (_, outer_values) in zip(readings[1:], readings):
            step = values[:len(values) - len(outer_values)]     # the values this step added
            for index, value in enumerate(step):
                if value.listp():
                    queue.append((value, location + [f"{name_of(code_hash)}, curried value {index}"]))


def _how_far(built: Build) -> str:
    """What a "no match" rests on: it covers only the programs the compiles happened to give."""
    looked = f"not found in {built.compiles} compile{'s' if built.compiles > 1 else ''}"
    if len(built.variants) == 1:
        return f"{looked}, which gave one program; that is not proof the source has no other"
    return f"{looked}, which gave {len(built.variants)} different programs; another one not seen is still possible"


def _report(recipe: Recipe, built: Build, found: _Found, **more) -> Report:
    return Report(recipe.name, built, found.result, location=found.location,
                  variant=None if found.mod_hash is None else built.mod_hashes.index(found.mod_hash),
                  details=list(found.details), warnings=list(built.warnings), commit=recipe.commit or None, **more)


def verify_puzzle(recipe: Recipe, puzzle: SExp, times: int = 16, *, allow_unpinned: bool = False,
                  fenced: bool = True, timeout: float = build.COMPILE_SECONDS, most: int | None = None,
                  on_more: Callable[[int, int], None] | None = None, sealed: bool = True,
                  memory: int = box.MEMORY_MB) -> Report:
    """Search a revealed puzzle for the recipe's code, at any depth.

    See `_compile_and_compare` for `most` and `on_more`, and `rebuild` for the rest.
    """
    searched = 0

    def search(mod_hashes: list[bytes]) -> _Found:
        nonlocal searched
        best, searched = _Found(), 0
        for location, readings in _places(puzzle):
            searched += 1
            if searched > MAX_PLACES:
                break
            for mod_hash in mod_hashes:                         # most common variant first
                result, details = _compare_place(recipe, readings, mod_hash)
                if result > best.result:
                    best = _Found(result, location, mod_hash, details)
            if best.result == Result.MATCH:
                break                                           # nothing can beat it
        return best

    layers = peel(puzzle)
    built, found = _compile_and_compare(recipe, times, search, most=most, on_more=on_more,
                                        allow_unpinned=allow_unpinned, sealed=sealed, fenced=fenced, timeout=timeout,
                                        memory=memory)
    report = _report(recipe, built, found, layers=layers)
    if searched > MAX_PLACES:
        report.warnings.append(f"the search stopped after {MAX_PLACES} places; a match deeper in was not looked for")
    if report.result == Result.NO_MATCH:
        report.details += [_how_far(built),
                           f"the recipe's code is not anywhere in this puzzle ({searched} places searched)"]
    elif report.variant:
        report.warnings.append(f"the match is with variant {report.variant + 1}, not the most common build")
    return report


def verify_hash(recipe: Recipe, target: bytes, times: int = 16, *, allow_unpinned: bool = False,
                fenced: bool = True, timeout: float = build.COMPILE_SECONDS, most: int | None = None,
                on_more: Callable[[int, int], None] | None = None, sealed: bool = True,
                memory: int = box.MEMORY_MB) -> Report:
    """Check a bare puzzle hash. It cannot be peeled, so it is compared as it is."""
    open_values = any(not v.pinned for v in recipe.curry or [])

    def compare(mod_hashes: list[bytes]) -> _Found:
        for mod_hash in mod_hashes:
            if target == mod_hash:
                if recipe.curry:
                    return _Found(Result.VALUES_DIFFER, mod_hash=mod_hash,
                                  details=["the hash is the code with nothing curried; the recipe expects values"])
                return _Found(Result.CODE_MATCH if recipe.curry is None else Result.MATCH, mod_hash=mod_hash,
                              details=["the hash is the code itself, with nothing curried"])
            if recipe.curry and not open_values \
                    and target == program.curried_hash(mod_hash, [v.hash for v in recipe.curry]):
                return _Found(Result.MATCH, mod_hash=mod_hash,
                              details=["the hash is the code with the recipe's values curried in"])
        return _Found()

    # With values left open the full hash cannot be worked out, so more compiles would not find it.
    built, found = _compile_and_compare(recipe, times, compare, again=not open_values, most=most, on_more=on_more,
                                        allow_unpinned=allow_unpinned, sealed=sealed, fenced=fenced, timeout=timeout,
                                        memory=memory)
    report = _report(recipe, built, found)
    if report.result == Result.NO_MATCH:
        report.details.append("no match. A hash cannot be unwrapped, so if the coin is wrapped (a CAT, a "
                              "singleton) check a revealed puzzle instead, or the inner puzzle's hash")
        if open_values:
            report.details.append("the recipe leaves some values open, and a hash can only be checked "
                                  "against a recipe that pins every value")
        report.details.append(_how_far(built))
    return report
