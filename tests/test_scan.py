"""The text scan for file names a pinned build must not follow. Nothing is compiled."""
import pytest

from staunch import scan


def found(tmp_path, text, include=()):
    source = tmp_path / "main.clsp"
    source.write_bytes(text if isinstance(text, bytes) else text.encode())
    return scan.find(source, list(include))


@pytest.mark.parametrize("name", [
    '"../x"', "'../x'", "../x", '"/x"', "/x", '"a/../x"', '".."',
    r'"\/x"', r'".\./x"',           # a backslash makes the next byte stand for itself
    "0x2e2e2f78", "3092327",        # "../x" and "/0'" written as numbers
    "#/x",                          # the dialects drop the "#"
])
def test_every_way_of_writing_a_name_is_read(tmp_path, name):
    assert found(tmp_path, f"(mod () (include {name}) 1)").what.startswith("includes ")


@pytest.mark.parametrize("name", ['"x"', "x", "sub/x.clib", '"./x"', '"..x"', '"a..b/x"', "*standard-cl-21*"])
def test_a_plain_name_is_allowed(tmp_path, name):
    assert found(tmp_path, f"(mod () (include {name}) 1)") is None


@pytest.mark.parametrize("form", [
    '("include" "../x")', "('include' /x)", '(0x696e636c756465 "../x")', "(#include /x)",
    '(include . ("../x"))', '(include\x0c"../x")', '(q . (include "../x"))',
    '(embed-file K hex "../x")', "(compile-file K /x)",
    "; a comment the older reader ends at a carriage return\r(include /x)",
    '; the newer reader does not: \r "\n(include /x) ; "',
    '#(include "../x" ())',
])
def test_other_spellings_of_a_form_are_read(tmp_path, form):
    assert found(tmp_path, f"(mod () {form}\n 1)")


@pytest.mark.parametrize("form", [
    "(include (f x))", "(include (unquote x))", "(include . (unquote x))", "(include)",
    '(list "include" x)', "(c include x)", "(q . embed-file)", "(_read x)", '(0x5f72656164 "x")',
    "(defun-inline f (p) (mod () (include p) 1))", '(defmac m () (qq (include "x")))',
])
def test_a_name_that_cannot_be_told_is_refused(tmp_path, form):
    assert found(tmp_path, f"(mod () {form} 1)")


@pytest.mark.parametrize("text", [
    '; (include "../x")\n(mod () 1)',
    '(mod () "(include \\"../x\\")" 1)',
    "(mod () (q . '; (include /x)') 1)",
])
def test_comments_and_strings_are_not_forms(tmp_path, text):
    assert found(tmp_path, text) is None
    assert found(tmp_path, text + '\n(include "../x")')       # control: a real form beside them


def test_the_line_and_the_name_are_reported_as_written(tmp_path):
    finding = found(tmp_path, "(mod ()\n  ; note\n  (include\n    '../x')\n  1)")
    assert (finding.path, finding.line, finding.what) == (tmp_path / "main.clsp", 3, "includes '../x'")


@pytest.mark.parametrize("text", [
    b"", b")))", b"(((", b'(include "unterminated', b"\xff\xfe(include \xff)", b"(include 0xzz)",
    b"(include " + b"9" * 5000 + b")", b"(" * 100_000, b"#", b"(a . )", b"-",
])
def test_broken_text_does_not_crash(tmp_path, text):
    found(tmp_path, text)


def test_files_that_include_each_other_are_read_once(tmp_path):
    (tmp_path / "a.clib").write_text("((include b.clib))")
    (tmp_path / "b.clib").write_text("((include a.clib))")
    assert found(tmp_path, "(mod () (include a.clib) 1)", [tmp_path]) is None


def test_a_data_file_is_not_read_for_names(tmp_path):
    (tmp_path / "data").write_text('(include "../x")')
    assert found(tmp_path, "(mod () (embed-file K sexp data) 1)", [tmp_path]) is None
    assert found(tmp_path, "(mod () (include data) 1)", [tmp_path])     # control: as source it is read
