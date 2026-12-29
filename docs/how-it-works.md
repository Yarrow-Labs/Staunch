# How it works

This document is for auditors and contributors. It says what Staunch checks,
what it trusts, what it cannot tell you, and where each step lives in the code.

## The steps

1. **Read the recipe** (`staunch/recipe.py`). The JSON is checked strictly:
   unknown fields, wrong types and paths that leave the checkout are refused, as
   are absolute paths and paths with a `..` step. Paths are otherwise kept as
   written, symlinks and all. The checkout root is wherever `--root` resolves to.
   Every curried value becomes a 32-byte tree hash, or "open" for `{"any": true}`.
2. **Preflight** (`verify.preflight`). Refuse unless the recipe names
   `clvm_tools_rs`, Staunch has that exact version (in the sealed box, 0.4.0;
   otherwise the installed one, which must match), every file exists, and, if
   the recipe names a commit, the checkout is at that commit with no uncommitted changes to the
   recipe's files. `git status` is asked about each path as written and, where
   a symlink makes it different, where it leads; if it fails, the recipe is
   refused. A named commit in a folder that is not a git checkout is refused
   too, unless `--allow-unpinned` is passed. Every git command Staunch runs
   ignores replace refs.
3. **Rebuild** (`verify.rebuild`). A recipe that names `clvm_tools_rs 0.4.0`
   compiles in the sealed box (`staunch/box.py`). With `--fence-only` or
   `--unfenced`, or for an older version, the installed native compiler is used
   (`staunch/build.py`). Staunch never changes from one to the other by itself.

   A pinned recipe (one whose commit passed preflight) is compiled from the commit's own files, exported to
   a scratch folder, not from the working tree, because ignored files and
   assume-unchanged edits can change a build without showing in `git status`.
   It is refused if the source or an include folder reaches, through a symlink,
   a file outside that export, or reaches a git submodule, whose folder is empty
   there: Staunch checks one project at a time.

   **File names** (`staunch/scan.py`). A pinned build, and any boxed or fenced
   build, is refused if the source, or a file it includes, names a file by an
   absolute path or with a `..` step. The source is read as text, never run, and an
   included name is read under every include folder. A name Staunch cannot read
   off the text is refused too: one worked out by the program, one inside a
   function or macro definition, or any use of the compiler's `_read`. This
   check gives a clear message; it is not the protection, which is the box and
   the fence.

   An unpinned build behind the fence needs this because the compiler takes a
   file it may not open as missing, looks further, and could silently use
   another in its place. For the same reason, with two or more include folders,
   it is refused if a symlink in the source or include folders leads outside the
   root. The box stops at a file it refuses; there these checks are a second
   lock.

   **Compile** the source N times (16 by default), up to 8 at once, each compile
   on its own. Each distinct program is a *variant*. Its *mod hash* is its tree
   hash, with any `precurry` values curried in. A compile still running after
   `--compile-timeout` seconds (600 by default) is killed, and after one fails
   no more are started. In the box, those still running are stopped as well.

   **The sealed box** (`staunch/box.py`, `staunch/_box_child.py`,
   `compiler/src/main.rs`). `staunch/chialisp-wasi.wasm` is the compiler's own
   source, unmodified, built for WebAssembly with a small driver that calls it
   the way `compile_clvm` does. One server process lasts for a whole check. It
   checks the module's SHA-256, turns it into machine code (with `wasmtime`),
   and forks a process for each compile, which makes a new instance of the
   module. What the module can reach is what the server gives it:

   - the project, read-only, at `/staunch-sealed-project`: the commit's exported
     files (pinned) or everything under `--root` (unpinned);
   - a way to hand over one program and an error text;
   - no other file, no network, no other process.

   The server first puts itself behind the file fence (below), with the project
   readable and nothing writable, so code that broke out of the sandbox would
   still be fenced.

   The compiler takes a file it cannot read as missing, and would silently use
   another of the same name from a later include folder. So the driver ends the
   compile at any failure to open or read a file, other than "it is not there"
   or "it is a folder". A symlink must be relative and must not leave the
   project. An absolute symlink, one that leaves the project even to come back,
   or a file you may not read, stops the compile.

   A compile in the box ends in one of these ways, and each has its own message.
   Only the first two say anything about the source; all but `ok` exit 2, and
   none is ever "no match":

   | End | Meaning |
   |---|---|
   | compile error | The compiler rejected the source |
   | panic | The compiler crashed on the source |
   | memory | Over the memory limit |
   | stack | Out of stack (16 MiB; not adjustable) |
   | refused | The box would not open or read a file |
   | time | Over the time limit |
   | box | Anything else: the box cannot run or broke down |

   **Memory.** `--compile-memory` (1024 MB by default, from 32 to 4096, the most
   a 32-bit module can address) limits the module's memory in each compile. Up
   to 8 compiles run at once, so a hostile source can use about 8 GB at the
   default, or 32 GB at the maximum. If the system runs short and kills a
   compile, that is a refusal. The native paths have no memory limit. An
   include of about 200 MB that is nearly all comments fits the default in both
   dialects; what a file holds matters more than its size, so other large files
   may need more.

   **With the installed compiler** (`--fence-only`, `--unfenced`, or an older
   version), each compile is a new Python process in a new scratch folder, which
   calls `clvm_tools_rs.compile_clvm`.

   **The fence** (`staunch/_fence_child.py`). The compiler lets a source read
   and write any file the user can, so each native compile process, and the
   box's server, puts up a Linux Landlock fence (kernel 5.13 or later) before it
   compiles. A native compile can read the source and include folders, plus the
   commit's exported files (pinned) or everything under `--root` (unpinned), and
   can write only its scratch folder. The kernel enforces this, and it cannot be
   lifted. The process first tries it on a test file. If the fence cannot be put
   up or does not hold, nothing is compiled (exit 2). `--unfenced` compiles with
   neither box nor fence.

   **More compiles before "no match"** (`verify._compile_and_compare`).
   `verify` compares after the first N compiles. Only if nothing matches, it
   compiles in further rounds of N (at least 16) and compares the programs it had not
   seen, until something matches or it has made `MAX_COMPILES` (128) compiles,
   or `MAX_COMPILES_UNSTABLE` (512) once it has seen more than one program.
   `--max-compiles` replaces both. A pinned build compiles the same export in
   every round. A compile that does not give a program in any round is a
   refusal, never "no match". The reason is a compiler step that visits helper
   functions in random order and can settle on different sizes
   ([chialisp issue 582](https://github.com/Chia-Network/chialisp/issues/582)).
   A hash check of a recipe that leaves listed values open has one round: it
   cannot work out the full hash, however often it compiles. `build` always
   compiles exactly N times.
4. **Get the target** (`staunch/fetch.py`, or the command line). A revealed
   puzzle in hex, a coin from a node, or a bare puzzle hash. A node's answer is
   checked: the revealed puzzle must hash to the coin's puzzle hash. A puzzle
   longer than `program.MAX_PUZZLE_BYTES` (64 KiB, `--max-puzzle-bytes`) is
   refused before it is parsed, since the parser takes seconds on a huge one.
   The limit applies to input from outside only, never to code Staunch compiles.
5. **Search** (`verify._places`). Starting with the whole puzzle, go
   breadth-first through every program curried into it: uncurry a place, and
   queue each curried value that is a pair. This finds the code at any depth,
   inside any wrapper, without needing to know the wrapper. A program curried
   in steps, `curry(curry(CODE, A), B)`, is read at every step
   (`program.uncurry_steps`): as itself, as `curry(CODE, A)` with B, and as
   CODE with A then B, which is the order CODE receives them. Values from every
   step are queued, each named by the step it came from. The search stops
   after `MAX_PLACES` (10,000) places, with a warning. Separately, `layers.peel`
   recognises Chia's standard layers (CAT2, singleton v1_1, standard wallet) for
   the report, and `layers.NAMES` names known puzzles along the way.
6. **Compare** (`verify._compare_place`). For every place and every variant:
   - the place's hash equals the mod hash: the code, with nothing curried; or
   - one of the place's curry steps, read from the outside in, leaves a
     program that hashes to the mod hash: the code; then each value curried on
     top of it, from every step, in order, is compared by tree hash with the
     recipe's. With `precurry`, the mod hash already includes the inner step, so
     only the values on top of it are compared.

   The strongest result wins; of equal results, the shallowest. A bare hash
   cannot be searched: it is compared with the mod hash, and with the mod hash
   curried with the recipe's values when the recipe pins them all.

## Why the search also enters compiled code

The compiler's output for a program with functions has the same shape as a
curry: the program's body, with its functions "curried" in. Staunch cannot tell
the two apart from the bytes, and does not try, so the search also reads a
program's own compiled functions as values. That costs a little time and
changes nothing else: a match needs a program that hashes to the recipe's
rebuild, and a recipe's rebuild includes its own functions.

## Why every comparison is by tree hash

A Chia puzzle hash *is* a tree hash, so comparing tree hashes compares exactly
what consensus compares. It also lets a recipe give a value by its hash alone,
and `program.curried_hash` computes a curried puzzle's hash from the hashes of
its parts, which `tests/test_program.py` checks against hashing the full program.

## What Staunch trusts

- **The compiler.** If it were wrong, Staunch's rebuild would be too. In the box
  it is the module that comes with Staunch. Anyone can rebuild it, byte for
  byte, from the compiler's own source with `compiler/build.sh`
  ([compiler/README.md](../compiler/README.md)), and every release is checked
  that way before it is published. Staunch checks the module's SHA-256 before it
  runs it, which catches a damaged or swapped file, not a tampered Staunch.
- **The installed compiler package** (`clvm_tools_rs`), where it is used
  (`--fence-only`, `--unfenced`, older versions). Staunch checks the version,
  not the package's integrity: install it from a source you trust.
- **`wasmtime`** (51.0.0, pinned), to keep the box sealed.
- **The `clvm` package**, for parsing serialized programs.
- **The Linux kernel**, to enforce the fence.
- **git**, for the commit check and for exporting the commit's files, and the
  local repository's configuration. In particular, a content filter (smudge
  filter) configured in the local repository is applied when the commit's files
  are exported, so it can change what is compiled. Replace refs are ignored.
- **Its own tables** in `layers.py`: the three standard layers it peels and the
  puzzles it names. `tests/test_layers.py` rebuilds each from Chia's published
  source. A wrong table would mislabel a report; it cannot cause a false match,
  because matching compares against the recipe's own rebuild only.

It does **not** trust the node (step 4), the recipe (step 1 and 2), or the
puzzle (it is only hashed and taken apart, never run).

## What Staunch cannot tell you

- **Whether the code is safe.** A MATCH says the source is what runs, nothing
  about whether the source is correct.
- **What the wrappers around the code do.** Staunch says where the code was
  found; the puzzles around it need their own recipes to be checked.
- **Code that is not curried in.** The search follows curried values. Code
  passed in a solution at spend time is not part of the puzzle, so it is not
  searched.
- **A file name the source hides.** The text check on file names is a
  convenience: Chialisp can write code while it compiles, so a name assembled
  from pieces gets past it. The box and the fence are what protect your files. A
  pinned build can reach only the commit's files, however the name is spelled.
- **What an unpinned source reads.** With no commit checked, a boxed or fenced
  source can read anything under `--root`, including files such as `.env` or `.git`, and
  can put what it reads into the program it builds. Do not point `--root` at a
  home folder.
- **Which file an unpinned build took, for a hostile source, with the installed
  compiler.** A name assembled while compiling is not checked, so behind the
  fence alone a read it refuses could turn into a read of a different file
  inside the project, with no error. The box stops the compile instead.
- **Hard links.** A hard link inside the project to a file outside it is
  readable in an unpinned build, in the box too. A pinned build compiles an
  export of the commit, which holds none of the checkout's hard links.
- **Where a source was compiled.** A source can put its own file path into the
  program (with `_get_compile_filename` and the like), so its output depends on
  that path. In the box the path is fixed: it starts with
  `/staunch-sealed-project`, wherever the project is on your disk. After that
  comes the file's place in the repository (pinned) or under `--root`
  (unpinned), so those two differ if `--root` is a folder inside the repository.
  A program built outside the box has another path in it and cannot match. With
  the installed compiler, a pinned build compiles in a randomly named folder, so
  such a source's mod hash changes from run to run, though one run can still
  call it stable.
- **Whether an outside file exists, with the installed compiler.** The fence
  keeps a source from what a file holds, not from the fact that it is there:
  Landlock does not restrict asking. The box holds only the project.
- **What the installed compiler package does.** The fence protects against the
  source, not against a malicious compiler package, which is imported before the
  fence goes up.
- **Anything, unfenced.** With `--unfenced` the source can read and write any
  file you can.
- **What a submodule holds.** A pinned build does not read a submodule's files:
  it refuses a recipe whose source or include folders reach one, and a `..`
  step that could climb into one. Check that project on its own.
- **Values the recipe leaves open.** They are shown, not judged.
- **Rare compiler variants.** A "no match" covers only the programs the
  compiles happened to give. A program that one compile in 8 gives is missed by
  16 compiles about 12% of the time, and almost never by 128; one in 120 is
  missed 87% of the time by 16, 34% by 128 and 1.4% by 512. Raise
  `--max-compiles` for a deeper check, or `-n` with `build`.
- **What a hash wraps.** A bare puzzle hash cannot be unwrapped. A hash check
  also assumes the recipe's `curry` values were curried in one step on top of
  the mod hash; for a puzzle curried in more steps, put the inner steps'
  values in `precurry`.
- **Code in a spend's solution**, such as a CAT's TAIL, which is revealed only
  when it runs. Cut it out and check it with `--puzzle-file`; it is the coin's
  TAIL if its tree hash is the coin's asset id.

## Reading the code

| File | Lines | What it does |
|---|---|---|
| `staunch/program.py` | ~190 | Parse, hash, curry and uncurry CLVM values. Everything else rests on this; read it first |
| `staunch/recipe.py` | ~170 | Parse and check a recipe |
| `staunch/box.py` | ~160 | The parent's side of the sealed box: start the server, turn how a compile ended into an error |
| `staunch/_box_child.py` | ~290 | The box's server: fence, load the module, fork a process per compile |
| `compiler/src/main.rs` | ~220 | The driver inside the module; ends a compile that is refused a file or runs out of memory |
| `staunch/build.py` | ~180 | Compile with the installed compiler in fresh processes; the errors and variants both ways share |
| `staunch/_fence_child.py` | ~160 | The file fence, and one native compile behind it |
| `staunch/scan.py` | ~230 | Find file names in source text that a pinned or fenced build must not follow |
| `staunch/layers.py` | ~80 | The standard layers, `peel`, and the names used in reports |
| `staunch/verify.py` | ~620 | Preflight, rebuild, search, compare; the `Result` and `Report` types |
| `staunch/fetch.py` | ~80 | Read a coin from a full node through `chia rpc` |
| `staunch/cli.py` | ~200 | The command line and the printed report |

The tests (`tests/`) pair every check with a control that must fail. They run
offline against real mainnet puzzles saved in `tests/fixtures/mainnet`,
Chia's own source in `tests/fixtures/chia_puzzles`, and three of warp.green's
puzzles, which are curried in two steps, in `tests/fixtures/warp_green`. Most
compile in the box or behind the fence, so they need x86_64 Linux with
Landlock:

| Test file | Covers |
|---|---|
| `test_program.py` | Hashing against Chia's known values, integer encoding, curry and uncurry, the shapes `uncurry` must refuse, and that code curried in steps runs as if curried once |
| `test_layers.py` | The layer table rebuilt from Chia's source; peeling real coins; a look-alike that must not peel |
| `test_verify.py` | Matches on real coins, including an NFT's layers and a plot NFT; controls for a changed source byte, puzzle byte, value, compiler or commit; which match wins; the search bound; code curried in steps, including warp.green's on mainnet; hashes; precurry; unstable sources; file names a pinned build refuses; recipe errors |
| `test_scan.py` | The text scan for file names: every way of writing one, comments and strings, broken text. Compiles nothing |
| `test_box.py` | The box and the fence, each alone and together, against sources that attack them; every way a compile can end; that a box that cannot run is a refusal; the same bytes as the native compiler; no process left behind |
| `test_module.py` | Which module it is, and that no failed file call inside it goes unnoticed (`module_host.py` makes the calls fail) |
| `test_package.py` | The wheel and source archive hold the module and its recipe, and an installed wheel compiles |
| `test_fence.py` | The fence against sources that attack it, each also compiled unfenced as a control; a fence that fails or does nothing; unpinned names that could be silently swapped |
| `test_timeout.py` | The time limit: the process is gone, queued compiles do not start, bad limits |
| `test_unstable.py` | The extra compiles before "no match", with a scripted compiler: where they stop, what is counted, the same export in every round; and one real unstable source |
| `test_cli.py` | The command line, `--coin` through a stand-in node, including one whose answer is wrong |

## The compiler findings behind the design

- **`clvm_tools_rs` is not always deterministic.** Some sources compile to more
  than one program, chosen at random per process. That is why each compile runs
  in a fresh process, or a new instance of the module with its own random
  numbers, and every variant is kept.
- **`run` and `compile_clvm` can disagree.** With clvm_tools_rs 0.4.0, the `run`
  command builds Chia's `cat_v2.clsp` into a program that differs from the
  published CAT2 in one constant, every time. `compile_clvm`, which Chia's
  build uses, reproduces it on 0.4.0 and on 0.1.48. `run` also reports a missing
  include as text with exit code 0, while `compile_clvm` raises.
