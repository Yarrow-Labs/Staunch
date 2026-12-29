# Checking a contract

This guide is for anyone who wants to know whether a coin on Chia is running
the code its project says it is: a user about to deposit, a wallet, an
explorer, an auditor.

## 1. What you need

- **Staunch:** `pip install staunch`. Python 3.10 or later.
- **Linux.** Staunch compiles in a **sealed box**: the compiler as a
  WebAssembly module, in a sandbox that holds only the project's own files,
  read-only. A **file fence** (Linux Landlock) surrounds the box. Without them,
  a source can make the compiler read and write any file you can. The box needs
  x86_64 Linux and a kernel with Landlock (5.13 or later); `pip` installs the
  rest.
- **Where the box cannot run,** Staunch refuses (exit 2). It never changes to
  another compiler by itself. You can choose `--fence-only` (the installed
  native compiler behind the fence, without the box; it still needs Landlock)
  or `--unfenced` (neither box nor fence; only for a source you trust). Staunch
  is for Linux: macOS and Windows are not supported or tested.
- **The project's source, checked out with git**, at the commit its recipe
  names: `git clone <repo> && git -C <folder> checkout <commit>`.
- **The project's recipe.** A small JSON file, usually published in the
  project's repo. If the project has none, you can write one yourself: see
  [Writing a recipe](recipes.md).
- **The right compiler.** The recipe names one, for example `clvm_tools_rs
  0.4.0`. A different compiler can give different bytes, so Staunch builds with
  that one or not at all. Version 0.4.0 comes with Staunch, in the box: the
  version installed on your machine does not matter. An older version must be
  the installed one (`pip install clvm_tools_rs==X`), and so must any version
  you use with `--fence-only` or `--unfenced`. Staunch works with no version
  later than 0.4.0.
- **Something to check:** a revealed puzzle, a coin id or a puzzle hash.

## 2. Getting something to check

**A coin that has been spent** has revealed its whole puzzle on chain. That is
the best thing to check, because Staunch can search all of it.

- *With a full node:* `staunch verify RECIPE --coin COIN_ID`. Staunch asks your
  node through `chia rpc` (use `--chia PATH` if `chia` is not on your PATH).
  It checks that the puzzle the node returns really hashes to the coin, so a
  wrong node cannot fool it.
- *Without a node:* most block explorers show a spend's "puzzle reveal" in hex.
  Save it to a file and use `--puzzle-file FILE`, or paste it with
  `--puzzle HEX`.

Coins of the same kind share the same code. If the coin you care about is
unspent, check any spent coin of the same contract, then check your coin's hash
(below).

**A coin that has not been spent** has shown only its puzzle hash. Use
`--hash PUZZLE_HASH`, or `--coin` and Staunch will fall back to the hash itself.
A hash cannot be unwrapped, so this works only when:

- the hash is of the project's own puzzle, not of a wrapper around it (for a
  CAT or a singleton, check the inner puzzle's hash instead), and
- the recipe pins every curried value, because a hash cannot be compared with a
  value left open.

## 3. Reading the report

```
MATCH: Chia CAT v2, one token (asset id db1a9020...)
  This is the recipe's code, with every value the recipe pins.
  Code found in: the whole puzzle
  - curried value 0: matches (bytes 37bef360...)
  - curried value 1: matches (bytes db1a9020...)
  - curried value 2: a program with tree hash e58b2cfc... (left open by the recipe)

Standard layers, outermost first:
  1. CAT2, puzzle hash a11df965...
       asset id (TAIL hash): db1a9020...
  2. standard wallet, puzzle hash e58b2cfc...
       synthetic public key: aaa3cc04...

Build: 16 compiles, one program (stable)
  variant 1: mod hash 37bef360... (16 of 16)
  Source: commit d122456f..., checked
  Fence: on, the compile could read only the project's own files
  Box: on, clvm_tools_rs 0.4.0 ran inside a WebAssembly sandbox
```

- **The first line is the answer.** See the table below.
- **"Code found in"** says where in the coin the recipe's code is. For an NFT's
  ownership layer it reads `singleton v1_1, curried value 1 > NFT state layer,
  curried value 3`: inside the singleton's value 1, then inside the state
  layer's value 3. Staunch searches every program curried into the coin, so it
  finds the code inside wrappers it has never heard of; those are shown by mod
  hash. It also finds code curried in more than one step, and then says so:
  the values are listed in the order the code receives them.
- **Curried values** are values baked into the code, such as a token's asset id
  or an owner's key. Each one the recipe pins is checked. A value the recipe
  leaves open is shown, so you can judge it yourself.
- **Standard layers** lists Chia's standard wrappers Staunch recognised (CAT2,
  singleton v1_1, standard wallet), with what it learned from each, such as a
  token's asset id.
- **Build** says how many compiles ran and how many different programs they
  gave. "Stable" is what you want to see.
- **Source** says whether the build came from the recipe's commit, checked, or
  from the working folder with no commit checked.
- **Fence** says whether the compiles were fenced. With `--unfenced` it reads
  `off (--unfenced)`.
- **Box** says whether they ran in the sealed box. It reads `off, the installed
  native compiler was used` with `--fence-only` or `--unfenced`, or when the
  recipe names an older compiler.

| Answer | What it means | What to do |
|---|---|---|
| MATCH | The code and every pinned value are what the recipe says | Nothing. Read the source, or have it audited, knowing it is what runs |
| MATCH (code only) | The code is right; the recipe pins no values | Look at the curried values listed. Are they the ones you expect? |
| NO MATCH, different values | Right code, but a value differs (named in the report) | Find out why. A different asset id, owner or setting may be a different contract |
| NO MATCH | The recipe's code is nowhere in this coin's puzzle | Don't rely on that source for this coin. Check you have the right recipe and coin |

### "No match" and unstable sources

Some sources compile to more than one program, at random: one compiler step
visits helper functions in random order and can settle on different sizes for
the result ([chialisp issue 582](https://github.com/Chia-Network/chialisp/issues/582)).
This happens with dialect `*standard-cl-23*` and later. The code on chain may be
a program that comes up only now and then, so a few compiles that all miss it do
not show that the source is wrong.

So when the first `-n` compiles give no match, `verify` keeps compiling, `-n` at
a time (at least 16), until something matches or it reaches 128 compiles in
all, or 512 once it has seen more than one program. It says so on stderr when it
starts, and again if the limit goes up. The chance of missing a program that one compile in 8, or one in 120, gives:

| Compiles | 1 in 8 | 1 in 120 |
|---|---|---|
| 16 | 12% | 87% |
| 128 | almost never | 34% |
| 512 | almost never | 1.4% |

A source seen to give only one program stops at 128, so a rare second program
has to show up by then for the check to go on to 512.

A final "no match" says how many compiles it made and how many programs they
gave. It is never proof that no other program exists. `--max-compiles N` sets
one limit in place of both; raise it to look further.

The price is time: a "no match" now takes about 8 times as long as a match, or
about 32 times for an unstable source. A match found in the first `-n` compiles,
or a value that differs, takes no longer than before. A `--hash` check of a
recipe that lists values and leaves some open also stops after `-n`, because
more compiles cannot give it a match.

Add `--json` for the same report as JSON, for scripts and services. The exit
code is the same as without it.

| Field | Holds |
|---|---|
| `recipe` | The recipe's name |
| `commit` | `named`: the recipe's commit, or `null`. `verified`: `true` only if it names one and the checkout passed the check |
| `result` | `match`, `code-match`, `values-differ` or `no-match` (the four answers above, in order) |
| `fenced` | `true` if the compiles could read only the project's own files; `false` with `--unfenced` |
| `sealed` | `true` if the compiles ran in the sealed box; `false` if the installed native compiler was used |
| `found_at` | Where the code was found, as printed; `null` if it was not found or a hash was checked |
| `variant` | Which build variant matched, counting from 0; `null` if none |
| `details` | The lines printed under the answer, such as each curried value |
| `warnings` | The warnings printed at the end |
| `layers` | The standard layers, outermost first: `name`, `hash` and what was learned from each |
| `variants` | Each program the compiles gave: `mod_hash`, `compiles` (how many gave it) and `of` (how many ran) |

A refusal (exit code 2) prints `Refused:` and its reason, not JSON.

## 4. When Staunch refuses

Staunch exits with code 2 and a line starting `Refused:` when it cannot
follow a recipe exactly. It never guesses its way round a problem.

| Message | Cause | Fix |
|---|---|---|
| `the recipe needs clvm_tools_rs X; this machine has Y` | The installed compiler is used (an older version, `--fence-only` or `--unfenced`), and it is the wrong one | `pip install clvm_tools_rs==X` (a virtual environment per version helps) |
| `the checkout is at ...; the recipe names ...` | Wrong commit checked out | `git -C <folder> checkout <commit>` |
| `the recipe names commit ...; ... is not a git checkout` | The source is not a git clone (a downloaded archive, say) | Clone it with git and check out the commit, or pass `--allow-unpinned` |
| `the recipe's files have uncommitted changes` | Local edits to the source | `git -C <folder> stash`, or check out a clean copy |
| `not found: ...` | Wrong `--root`, or a path the recipe gets wrong | Point `--root` at the project's checkout |
| `... is a symlink leading outside the files of commit ...` | The commit contains a symlink leading outside the repository, so what it points to is not pinned | The project should commit the file itself |
| `... is a git submodule` | The recipe's files reach a git submodule, a separate project nested in this one, which a pinned build does not read | Check the nested project on its own: point `--root` at the submodule and use a recipe that names its commit |
| `... line N includes ...` (or `embeds`, `has "include"`, `uses "_read"`) | The source names a file by an absolute path or with `..`, or in a way Staunch cannot read, so it may not be one of the commit's own files | The project should name its files by plain paths inside its include folders |
| `points outside the checkout` | A recipe path leads out of the checkout | The recipe is wrong. Staunch refuses a recipe path outside the checkout |
| `... is an absolute path` | A recipe path is written from the top of the filesystem | The recipe is wrong. It should give the path from the checkout root |
| `... has a ".." step` | A recipe path goes up a folder with `..` | The recipe is wrong. It should give the path from the checkout root without one |
| `the working tree could not be checked` | `git status` failed, so local edits cannot be ruled out | Fix what git reports (the message quotes it), or clone afresh |
| `... is not in commit ...` | A file the recipe names is not part of the commit | The recipe is wrong, or names the wrong commit |
| `the sealed box could not compile ...: ...` | The box cannot run here (not x86_64 Linux, `wasmtime` missing, the module changed, and so on) or broke down (for example, the system killed a compile for lack of memory). It says nothing about the source | Follow the reason given. `--fence-only` uses the installed compiler without the box |
| `the compile of ... could not be fenced: ...` | The fence cannot be put up here; the message says why | Use Linux 5.13 or later with Landlock. If you trust the source, `--unfenced` |
| `the compile of ... was stopped at the memory limit of ... MB` | A compile in the box needed more memory than the limit (1024 MB by default): a very large file, or a source that never stops growing | For a large file, `--compile-memory MB` (up to 4096) |
| `the compile of ... was stopped because it ran out of stack` | The code nests too deeply, or calls itself without end while it compiles | This limit cannot be raised. The source has to be simpler |
| `the compile of ... was stopped because the sealed box refused it ...` | A file the box will not open: an absolute symlink, a symlink that leaves the project (even if it comes back), a file you may not read, or a source that tries to write | Make the link relative or put the file itself in its place; check that you may read the file |
| `... Permission denied: ...` | A file of the project that you may not read | Fix the file's permissions |
| `... is a symlink leading outside ..., or lies under one; a sealed compile cannot follow it` (or `a fenced compile`) | No commit was checked, the recipe has two or more include folders, and a symlink among its files leads outside `--root` | Put the file itself in the project, or point `--root` at a folder that holds both. If you trust the source, `--unfenced` |
| `... in a sealed build every file must be named by a plain path ...` (or `a fenced build`) | No commit was checked, and the source names a file by an absolute path or with `..`, or in a way Staunch cannot read | The project should name its files by plain paths inside its include folders. If you trust the source, `--unfenced` |
| `compile failed ...` | The source does not compile as the recipe says | Often a missing `include` folder; the message names the file |
| `The compile can read only the project's own files.` (under `compile failed`) | The compiler could not get at a file, perhaps one that is kept from it | Check `--root` and the include folders. A source that needs a file from outside the project cannot be checked without `--unfenced` |
| `the compile of ... was stopped at the time limit of ... seconds` | One compile took longer than the limit (600 seconds by default) | Some honest sources are slow: raise it with `--compile-timeout SECONDS` |
| `Staunch itself broke down (...)` | A fault in Staunch, or the machine ran out of memory. It says nothing about the source or the puzzle | Free some memory if that was the cause; otherwise report it, with the lines printed above the message |
| `the node's puzzle reveal does not hash to the coin's puzzle hash` | The node returned a wrong puzzle | Use another node; do not trust this one |

### Memory and files

- The memory limit is for **each compile**, and up to 8 run at once. A hostile
  source can therefore use about 8 GB at the default, or about 32 GB at the
  4096 MB maximum. If the system runs out and stops a compile, that is a
  refusal, never a "no match".
- Only the box has a memory limit. With `--fence-only`, `--unfenced` or an older
  compiler there is none.
- How much memory a large include needs depends on what is in it. One of about
  200 MB that is nearly all comments fits the default limit, in classic and
  `*standard-cl-23*` sources. That much code or data may not fit: a single
  200 MB value went over the limit in a classic source. A larger file may need
  `--compile-memory`. A very long list can run out of stack instead, which no
  option raises.
- In the box, a symlink must be relative and must not leave the project. An
  absolute symlink stops the compile, even if it points inside the project.
- A hard link inside the project is read like any other file, wherever else
  that file is linked. See
  [What Staunch cannot tell you](how-it-works.md#what-staunch-cannot-tell-you).

## 5. Warnings worth reading

- **"this source is unstable"**: the compiler turned the source into more than
  one program. Staunch checks against all the ones it saw and says which one
  matched.
  It is not a sign of foul play: it is a known compiler behaviour. But a
  project should fix it, because users' tools may build a different variant.
  Use `--strict` to make it an error (exit 3).
- **"the commit was not checked"**: you passed `--allow-unpinned` for a
  folder that is not a git checkout, so the files were built as they are. They
  may not be the commit's.
- **"the compile was not fenced"**: you passed `--unfenced`, so the source
  could read and write files on your machine while it compiled.
- **"the recipe names no commit"**: Staunch cannot tell which version of the
  source you checked. Prefer recipes that name one.
- **"the coin is unspent"**: only its hash could be checked; see section 2.

## 6. Command reference

```
staunch build  RECIPE [--root DIR] [-n N] [--compile-timeout SECONDS] [--compile-memory MB] [--strict]
               [--allow-unpinned] [--fence-only | --unfenced]
staunch verify RECIPE [--root DIR] [-n N] [--compile-timeout SECONDS] [--compile-memory MB] [--strict]
               [--allow-unpinned] [--fence-only | --unfenced]
               [--max-compiles N] [--json] [--chia PATH] [--max-puzzle-bytes N]
               (--puzzle HEX | --puzzle-file FILE | --coin COIN_ID | --hash PUZZLE_HASH)
```

- `--root DIR`: the checkout the recipe's paths start from. Default: the
  recipe's own folder. If no commit is checked, the source can read anything
  under this folder, including files such as `.env` or `.git`, so do not point
  it at your home folder.
- `-n N`: compiles per check. Default 16. More finds rarer variants and takes
  longer. `build` compiles exactly this many times; `verify` compiles more if
  nothing matches.
- `--max-compiles N` (`verify` only): the most compiles before answering "no
  match", in place of both 128 and 512. With N no larger than `-n`, there are no
  extra compiles. See [No match and unstable sources](#no-match-and-unstable-sources).
- `--compile-timeout SECONDS`: stop a compile that takes longer than this, and
  refuse (exit 2). Default 600. The limit is per compile, not for the whole run.
  After one fails, no more are started.
- `--compile-memory MB`: the most memory one compile in the box may use. Default
  1024, from 32 to 4096. See [Memory and files](#memory-and-files).
- `--strict`: exit 3 if the source compiles more than one way.
- `--allow-unpinned`: if the recipe names a commit but `--root` is not a git
  checkout, build the files as they are, with a warning, instead of refusing.
  It does not allow a wrong commit or uncommitted changes.
- `--fence-only`: use the installed native compiler behind the file fence, not
  the sealed box. A recipe that names a compiler older than 0.4.0 always does.
- `--unfenced`: use the installed native compiler with neither box nor fence,
  for a source you trust: it can read and write your files. A pinned build still
  refuses the file names and symlinks it would otherwise refuse. It cannot be
  combined with `--fence-only`.
- `--max-puzzle-bytes N`: refuse a puzzle longer than N bytes (exit 2). Default
  65,536; the largest real puzzle we have tested is under 5,000. Applies to
  `--puzzle`, `--puzzle-file` and `--coin`.

Exit codes: 0 match · 1 no match · 2 refused · 3 unstable (with `--strict`).
