import json
import shutil
from pathlib import Path

import pytest

from staunch import box, program, verify

FIXTURES = Path(__file__).parent / "fixtures"
CHIA = FIXTURES / "chia_puzzles"
MAINNET = FIXTURES / "mainnet"
WARP = FIXTURES / "warp_green"
TIMES = 4   # compiles per check in tests; the default of 16 is for real use


def reveal(name: str):
    """A puzzle revealed on mainnet: tests/fixtures/mainnet/<name>.json."""
    return program.from_hex(json.loads((MAINNET / f"{name}.json").read_text())["puzzle_reveal"])


def recipe_json(name: str) -> dict:
    return json.loads((CHIA / f"{name}.recipe.json").read_text())


@pytest.fixture
def chia_copy(tmp_path):
    """A writable copy of Chia's puzzle fixtures, for recipes and edits."""
    dest = tmp_path / "chia_puzzles"
    shutil.copytree(CHIA, dest)
    return dest


def write_recipe(folder: Path, recipe: str, **changes) -> Path:
    """A copy of fixture recipe `recipe` with `changes`, written to `folder`."""
    raw = recipe_json(recipe)
    raw.update(changes)
    path = folder / f"{recipe}.test.json"
    path.write_text(json.dumps(raw))
    return path


@pytest.fixture
def native(monkeypatch):
    """Recipes compile with the installed compiler, as if the box held some other version."""
    monkeypatch.setattr(box, "VERSION", "0.0.0")


@pytest.fixture(autouse=True)
def few_compiles(monkeypatch):
    """No extra compiles before "no match" in the tests of other things: one round, as quick as before.

    test_unstable.py puts the real limits back.
    """
    monkeypatch.setattr(verify, "MAX_COMPILES", 1)
    monkeypatch.setattr(verify, "MAX_COMPILES_UNSTABLE", 1)
