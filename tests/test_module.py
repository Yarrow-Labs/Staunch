"""The compiler module on its own: which one it is, and that no failed file call goes unnoticed.

The compiler takes a file it cannot read as missing and uses one of the same name
from a later include folder. In these cases that is a decoy, another program.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from staunch import box

ROOT = Path(__file__).parents[1]
pytest.importorskip("wasmtime")


def test_the_module_the_code_and_the_recipe_agree():
    assert hashlib.sha256(box.MODULE.read_bytes()).hexdigest() == box.MODULE_SHA256
    assert (ROOT / "compiler" / "SHA256").read_text() == f"{box.MODULE_SHA256}  {box.MODULE.name}\n"


def test_the_module_is_built_from_the_version_the_box_says():
    lock = (ROOT / "compiler" / "Cargo.lock").read_text()
    [package] = [part for part in lock.split("[[package]]") if 'name = "clvm_tools_rs"' in part]
    assert f'version = "{box.VERSION}"' in package


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    done = subprocess.run([sys.executable, str(Path(__file__).with_name("module_host.py")), str(box.MODULE),
                           str(tmp_path_factory.mktemp("module") / "project")], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    outcomes = json.loads(done.stdout)
    right, decoy = outcomes["right"], outcomes["decoy"]         # controls: the two programs, and no fault
    assert right["code"] == decoy["code"] == 0 and right["programs"] != decoy["programs"]
    return outcomes


@pytest.mark.parametrize("case", ["read, first", "read, later", "read, at the end", "read the source", "open",
                                  "look at the folder"])
def test_a_failed_file_call_ends_the_compile(outcomes, case):
    got = outcomes[case]
    assert got["hits"] == 1 and got["code"] == 6 and got["programs"] == []
    assert "a file was refused: errno 29: " in got["said"]


@pytest.mark.parametrize("case, same_as, hits", [
    ("right, big", "right", 0),
    ("read interrupted", "right", 1),
    ("open interrupted", "right", 1),
    ("size unknown", "right", 1),
    ("a folder, other number", "decoy", 1),         # a folder is no file: the native compiler moves on too
])
def test_what_a_native_compile_survives_is_survived(outcomes, case, same_as, hits):
    got = outcomes[case]
    assert got["hits"] == hits and got["code"] == 0 and got["programs"] == outcomes[same_as]["programs"]


def test_a_file_too_large_to_hold_is_out_of_memory(outcomes):
    got = outcomes["size of 3 GB"]
    assert got["hits"] == 1 and got["code"] == 5 and got["programs"] == []
