# Changelog

## 0.3.0 (not released yet)

- Behaviour change: a recipe that names `clvm_tools_rs 0.4.0` now compiles in a
  sealed box: the same compiler, built as a WebAssembly module that comes with
  Staunch, in a sandbox that holds the project's own files, read-only, and
  nothing else. It runs behind the file fence as before, so a hostile source
  would have to get through both. The programs are the same as before. The
  installed `clvm_tools_rs` is not used, so its version no longer matters there.
  Recipes that name an older version use the installed compiler, as before.
- Behaviour change: the box runs on x86_64 Linux only. Where it cannot run,
  Staunch refuses (exit 2) and never changes to another compiler by itself. The
  new `--fence-only` uses the installed compiler behind the fence, as 0.2 did.
  `--unfenced` means what it did: neither fence nor box. The two exclude each
  other.
- Behaviour change: in the box, a source or include file reached through an
  absolute symlink, or through one that leaves the project, stops the compile
  (exit 2), even if the link leads back inside. So does a file you may not read.
  The compiler alone would take such a file as missing, and could silently use
  another one of the same name.
- Behaviour change: a compile in the box may use 1024 MB of memory.
  `--compile-memory MB` changes the limit, up to 4096. A compile that runs out of
  memory, stack or time, or is refused a file, is a refusal (exit 2) with its own
  message, never "no match".
- Fixed: if Staunch itself crashed, for example on a recipe nested too deeply to
  read, it exited with 1, the code for "no match". It now exits with 2, and still
  shows what went wrong.
- In the box, a source that builds its own file path into its program gives the
  same program wherever the project is. Its path there starts with
  `/staunch-sealed-project`.
- After a compile in the box fails, those still running are stopped as well.
- Reports have a `Box:` line and `--json` has `sealed`. In the library, `rebuild`,
  `verify_puzzle` and `verify_hash` take `sealed` and `memory`.
- New dependency on x86_64 Linux: `wasmtime` 51.0.0.
- `compiler/` rebuilds the module from the compiler's own source, byte for byte.
  Every release is checked that way before it is published. The licences of what
  the module contains are in `staunch/chialisp-wasi.LICENSES.txt`.

## 0.2.1 (2026-12-29)

- Fixed: `verify` could answer "no match" for a source that compiles to more
  than one program, when the one on chain did not come up. After a first round
  of `-n` compiles with no match, it now compiles on, up to 128 times, or 512
  once it has seen two programs, and says on stderr that it is doing so.
- Behaviour change: a "no match" is now slower, and says how many compiles it
  made and how many programs they gave. `--max-compiles N` sets the limit.
  `build` still compiles exactly `-n` times. The library's `verify_puzzle` and
  `verify_hash` behave the same way, and take `most` and `on_more`.

## 0.2.0 (2026-12-28)

- Behaviour change: every compile now runs behind a file fence (Linux Landlock,
  kernel 5.13 or later), because the compiler lets a source read and write any
  file you can. It can read only the project's own files and write only a
  scratch folder. Where the fence cannot be put up, including on macOS and
  Windows, Staunch now refuses (exit 2). `--unfenced` compiles without it, for a
  source you trust. Reports have a `Fence:` line, `--json` has `fenced`, and
  `--unfenced` adds a warning.
- A recipe that names a commit is now compiled from that commit's own files,
  exported to a scratch folder, so ignored files and assume-unchanged edits in
  the working tree can no longer change the build.
- Behaviour change: a recipe that names a commit is now refused (exit 2) if the
  root is not a git checkout, instead of being built from the folder with a
  warning. `--allow-unpinned` restores the old behaviour. Reports and `--json`
  now say whether the commit was checked.
- A pinned build is now refused (exit 2) if the source or an include folder
  reaches a file outside the commit's own files through a symlink.
- A pinned build is now refused (exit 2) if the source or an include folder
  reaches a git submodule. A submodule is a separate project: check it on its
  own, with `--root` at the submodule and a recipe that names its commit.
- Behaviour change: a pinned build, and a fenced unpinned one, is now refused
  (exit 2) if the source, or a file it includes, names a file by an absolute
  path or with a `..` step, or in a way that cannot be read off the text.
- Behaviour change: a fenced unpinned build with two or more include folders is
  now refused (exit 2) if a symlink in its files leads outside the root.
- Behaviour change: each compile is now stopped after 600 seconds (exit 2);
  `--compile-timeout SECONDS` changes the limit. After a compile fails, no more
  are started.
- `clvm_tools_rs` is now capped at 0.4.0. Later compilers ship under another
  package name, `chialisp`.
- On Python 3.10, `chia_rs` (which `clvm` needs) is held below 0.53, the first
  version with no ready-made package for 3.10, so that Staunch installs there.
- A node that times out, or replies with something other than what was asked
  for, is now refused with a message (exit 2) instead of crashing with exit 1,
  the code for no match.
- Fixed: a source or include folder swapped for a symlink in the working tree
  could make a pinned build compile a different file from the commit and still
  report the commit as checked. A pinned build now looks in the commit for the
  path the recipe writes. A failing `git status` is now refused (exit 2)
  instead of passing the check, and `git replace` refs are ignored.
- Behaviour change: a recipe path that is absolute, or has a `..` step, is now
  refused (exit 2), even if it stays inside the checkout.

## 0.1.1 (2026-10-22)

- A puzzle read from `--puzzle`, `--puzzle-file` or a node is refused if it is
  longer than 64 KiB (exit 2), because parsing a huge puzzle takes seconds and
  the largest real one we have is under 5 KB. `--max-puzzle-bytes N` raises or
  lowers the limit. Programs Staunch compiles itself are not limited.
- Releases are published to PyPI from a version tag by GitHub Actions.

## 0.1.0 (2026-10-18)

First release.

- `staunch verify` checks a recipe against a revealed puzzle, a coin (through a
  full node) or a puzzle hash, and `staunch build` prints a recipe's mod hash.
- Recipes: format 1, with a pinned compiler version, a commit check, curried
  and precurried values (`int`, `bytes`, `program`, `hash`, `any`).
- The whole puzzle is searched for the recipe's code, at any depth, and the
  report says where it was found. CAT2, singleton v1_1 and standard wallet
  layers are recognised and described. Code curried in several steps is found
  too, with its values in the order the code receives them.
- `--json` output, documented in the guide.
- Tested on 115 puzzles from Chia, TibetSwap and warp.green (each rebuilds to
  its published binary), and on live mainnet coins of the 32 seen in use, 9 of
  them warp.green's.
- Every source is compiled many times in fresh processes; every variant is reported.
