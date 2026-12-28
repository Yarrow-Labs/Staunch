"""Find the file names in Chialisp source that a build must not follow.

The compiler follows a file name wherever it leads: an absolute path, or one
with a ".." step, can read a file the commit does not hold, and behind the
fence a refused file can be silently replaced by another. So pinned builds and
fenced builds refuse such names. This module reads the source as text, never
running it, and reports the first one, in the source or in any file it includes.

`clvm_tools_rs` has two readers that split text differently (one for the
original language, one for the `*standard-cl-*` dialects), so every file is
read both ways and a name that either reader would see counts.

The limit: a program can also build a file read while it is being compiled,
with no sign of it in the text. No reading of the text can find that; the fence
(`_fence_child.py`) is what protects the files.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, NamedTuple

# Each form that reads a file, with the position of the file name in it.
NAME_AT = {b"include": 1, b"embed-file": 3, b"compile-file": 2}
VERB = {b"include": "includes", b"embed-file": "embeds", b"compile-file": "compiles"}
SCANNED = {b"include", b"compile-file"}     # what these read is source, with names of its own
RAW_READ = b"_read"                         # the compiler's own read operator, open to any source
DEFINITIONS = {b"defun", b"defun-inline", b"defmacro", b"defmac"}
# Names the compiler answers itself, without reading a file.
BUILT_IN = {b"*macros*", b"*standard-cl-21*", b"*standard-cl-22*", b"*standard-cl-23*",
            b"*standard-cl-23.1*", b"*standard-cl-24*", b"*strict-cl-21*"}

CLASSIC_SPACE = frozenset(b" \t\r\n")
MODERN_SPACE = frozenset(b" \t\r\n\x0b\x0c\x85\xa0")


class Finding(NamedTuple):
    path: Path      # the file holding the name
    line: int
    what: str       # reads on from "<file> line <n>"


class Atom(NamedTuple):
    value: bytes | None     # what the compiler makes of it; None if that cannot be told
    written: str
    line: int


@dataclass
class List:
    items: list
    line: int
    structured: bool = False    # written `#(...)`, which the compiler rearranges
    dot: int | None = None      # how many items came before a "."


# --- reading text ----------------------------------------------------------------

def _number(digits: bytes, modern: bool) -> bytes | None:
    """The bytes a hex or decimal atom stands for; the atom itself if it is neither."""
    if digits[:2] == b"0x" or (digits[:2] == b"0X" and not modern and len(digits) > 2):
        body = digits[2:].decode("latin-1")
        try:
            return bytes.fromhex("0" * (len(body) % 2) + body) if body.isalnum() or not body else None
        except ValueError:
            return None
    unsigned = digits[1:] if digits[:1] in (b"-", b"+") else digits
    if not (unsigned[:1].isdigit() and all(c in b"0123456789_" for c in unsigned)):
        return digits
    try:
        n = int(unsigned.replace(b"_", b""))
    except ValueError:      # too long for Python to convert
        return None
    n = -n if digits[:1] == b"-" else n
    return n.to_bytes((n + (n < 0)).bit_length() // 8 + 1, "big", signed=True) if n else b""


def _quoted(text: bytes, start: int) -> tuple[bytes, int | None]:
    """The string opening at `start`: its value, and where it ends (None if it never does)."""
    value, i = bytearray(), start + 1
    while i < len(text):
        if text[i] == text[start]:
            return bytes(value), i + 1
        if text[i] == ord("\\"):
            i += 1                  # the next byte stands for itself
        value += text[i:i + 1]
        i += 1
    return bytes(value), None


def _word_end(text: bytes, start: int, modern: bool) -> int:
    """Where the atom starting at `start` ends."""
    space, stops = (MODERN_SPACE, b")") if modern else (CLASSIC_SPACE, b"()")
    i = start + 1
    if modern and text[start:i] == b"#":
        i += 1                      # whatever follows "#" belongs to the atom
    while i < len(text) and text[i] not in space and text[i] not in stops:
        i += 1
    return i


def _tokens(text: bytes, modern: bool) -> Iterator[tuple[str | Atom, int]]:
    """Split source into "(", "#(", ")", "." and atoms, each with its line."""
    space = MODERN_SPACE if modern else CLASSIC_SPACE
    line_ends = b"\n" if modern else b"\r\n"
    i, line, counted = 0, 1, 0
    while i < len(text):
        line, counted = line + text.count(b"\n", counted, i), i
        char = text[i:i + 1]
        if text[i] in space:
            i += 1
        elif char == b";":
            while i < len(text) and text[i] not in line_ends:
                i += 1
        elif char in (b"(", b")", b"."):
            yield char.decode(), line
            i += 1
        elif modern and text[i:i + 2] == b"#(":
            yield "#(", line
            i += 2
        elif char in (b'"', b"'"):
            value, end = _quoted(text, i)
            if end is None:
                return              # unterminated: the compiler cannot read it either
            yield Atom(value, text[i:end].decode("utf-8", "replace"), line), line
            i = end
        else:
            end = _word_end(text, i, modern)
            word = text[i:end]
            value = word[1:] if modern and len(word) > 1 and word[:1] == b"#" else word
            yield Atom(_number(value, modern), f'"{word.decode("utf-8", "replace")}"', line), line
            i = end


def _close(node: List) -> None:
    """Join a dotted tail that is a list: `(a . (b c))` is `(a b c)`."""
    if node.dot is not None and len(node.items) == node.dot + 1 and isinstance(node.items[-1], List):
        node.items[-1:] = node.items[-1].items


def parse(text: bytes, *, modern: bool) -> list:
    """The forms in `text`. Never fails: a stray ")" is skipped, open lists are closed."""
    top = List([], 1)
    open_lists = [top]
    for token, line in _tokens(text, modern):
        if isinstance(token, Atom):
            open_lists[-1].items.append(token)
        elif token in ("(", "#("):
            node = List([], line, token == "#(")
            open_lists[-1].items.append(node)
            open_lists.append(node)
        elif token == ".":
            open_lists[-1].dot = len(open_lists[-1].items)
        elif len(open_lists) > 1:
            _close(open_lists.pop())
    while len(open_lists) > 1:
        _close(open_lists.pop())
    return top.items


# --- finding the names -----------------------------------------------------------

def leads_outside(name: bytes) -> bool:
    return name.startswith(b"/") or b".." in name.split(b"/")


def _form(node: List, unsure: str | None) -> tuple[bytes | None, str | None]:
    """A file-reading form's (name of a source file to look for, what is wrong)."""
    head, at = node.items[0].value, NAME_AT[node.items[0].value]
    word = head.decode()
    if unsure:
        return None, f'has "{word}" {unsure}'
    name = node.items[at] if at < len(node.items) else None
    unquoted = any(isinstance(item, Atom) and item.value == b"unquote" for item in node.items)
    if unquoted or not isinstance(name, Atom) or name.value is None:
        return None, f'has "{word}" with a file name that is not written out'
    if leads_outside(name.value):
        return None, f"{VERB[head]} {name.written}"
    return (name.value if head in SCANNED else None), None


def _read_forms(forms: list) -> Iterator[tuple[int, bytes | None, str | None]]:
    """Every file-reading form at any depth, in the order written.

    Yields (line, name of a source file to look for, what is wrong).
    """
    todo = [(node, None) for node in reversed(forms)]     # (node, why its names cannot be trusted)
    while todo:
        node, unsure = todo.pop()
        if isinstance(node, Atom):
            if node.value == RAW_READ:
                yield node.line, None, 'uses "_read", which reads whatever file the program works out'
            elif node.value in NAME_AT:
                yield node.line, None, (f'uses "{node.value.decode()}" other than at the start of a form, '
                                        "so the file it reads cannot be told")
            continue
        rest = node.items
        head = rest[0].value if rest and isinstance(rest[0], Atom) else None
        if node.structured:
            unsure = "inside a #( ) list, which the compiler rearranges"
        if head in NAME_AT:
            name, wrong = _form(node, unsure)
            yield node.line, name, wrong
            rest = rest[1:]
        elif head in DEFINITIONS:
            unsure = f"inside a {head.decode()}, which can put something else in place of the name"
        todo.extend((item, unsure) for item in reversed(rest))


def find(source: Path, include: list[Path]) -> Finding | None:
    """The first name a build must not follow, in `source` or a file it includes.

    An included name is looked for under every include folder, not just the
    first that has it, and each file found is read, once.
    """
    files = [source]
    seen = {os.path.realpath(source)}
    for path in files:          # the list grows as we go
        if not os.path.isfile(path):
            continue
        text = path.read_bytes()
        found = [f for modern in (False, True) for f in _read_forms(parse(text, modern=modern))]
        if wrong := [(line, what) for line, _, what in found if what]:
            return Finding(path, *min(wrong, key=lambda f: f[0]))
        for name in dict.fromkeys(name for _, name, _ in found if name is not None):
            if name in BUILT_IN:
                continue
            for folder in include:      # named as the compiler names it
                candidate = os.path.join(folder, name.decode("utf-8", "replace"))
                if os.path.isfile(candidate) and os.path.realpath(candidate) not in seen:
                    seen.add(os.path.realpath(candidate))
                    files.append(Path(candidate))
    return None
