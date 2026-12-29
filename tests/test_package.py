"""What gets published: the wheel and the source archive hold the module, and an installed wheel works."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from conftest import CHIA
from staunch import box

pytest.importorskip("setuptools", minversion="77")
ROOT = Path(__file__).parents[1]
SHIPPED = ["staunch/chialisp-wasi.wasm", "staunch/chialisp-wasi.LICENSES.txt", "staunch/box.py",
           "staunch/_box_child.py", "staunch/_fence_child.py"]
RECIPE = ["compiler/build.sh", "compiler/SHA256", "compiler/Cargo.toml", "compiler/Cargo.lock", "compiler/README.md",
          "compiler/src/main.rs"]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """(wheel, source archive), built from a copy of the tree with nothing fetched."""
    folder = tmp_path_factory.mktemp("package")
    tree = folder / "tree"
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(".*", "dist", "build", "*.egg-info", "__pycache__"))
    for kind in ("sdist", "wheel"):
        code = f"import sys\nfrom setuptools import build_meta\nbuild_meta.build_{kind}(sys.argv[1])"
        done = subprocess.run([sys.executable, "-c", code, str(folder)], cwd=tree, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    [wheel], [sdist] = folder.glob("*.whl"), folder.glob("*.tar.gz")
    return wheel, sdist


def test_the_wheel_holds_the_module(built):
    with zipfile.ZipFile(built[0]) as wheel:
        assert set(SHIPPED) <= set(wheel.namelist())
        assert hashlib.sha256(wheel.read(SHIPPED[0])).hexdigest() == box.MODULE_SHA256
        [metadata] = [wheel.read(name).decode() for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
    [needs] = [line for line in metadata.splitlines() if line.startswith("Requires-Dist: wasmtime")]
    for part in ("wasmtime==51.0.0", 'platform_machine == "x86_64"', 'sys_platform == "linux"'):
        assert part in needs


def test_the_source_archive_holds_the_module_and_its_recipe(built):
    with tarfile.open(built[1]) as archive:
        top = archive.getnames()[0].split("/")[0]
        assert {f"{top}/{name}" for name in SHIPPED + RECIPE} <= set(archive.getnames())
        assert hashlib.sha256(archive.extractfile(f"{top}/{SHIPPED[0]}").read()).hexdigest() == box.MODULE_SHA256
        assert archive.getmember(f"{top}/compiler/build.sh").mode & 0o100


def test_an_installed_wheel_compiles(built, tmp_path):
    """The wheel is unpacked into an empty environment, which borrows this one's other packages."""
    env = tmp_path / "env"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
    [site] = env.glob("lib/python3*/site-packages")
    with zipfile.ZipFile(built[0]) as wheel:
        wheel.extractall(site)
    import wasmtime
    (site / "borrowed.pth").write_text(f"{Path(wasmtime.__file__).parents[1]}\n")
    python = [str(env / "bin" / "python"), "-c"]
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    where = subprocess.run([*python, "import staunch; print(staunch.__file__)"], cwd=tmp_path, env=clean,
                           capture_output=True, text=True, check=True).stdout.strip()
    assert Path(where).is_relative_to(site)         # the wheel, not this checkout
    done = subprocess.run([*python, "import sys; from staunch.cli import main; sys.exit(main(sys.argv[1:]))",
                           "verify", str(CHIA / "standard_wallet.recipe.json"), "--hash", "00" * 32, "-n", "1",
                           "--max-compiles", "1", "--json"], cwd=tmp_path, env=clean, capture_output=True, text=True)
    assert done.returncode == 1, done.stderr
    assert json.loads(done.stdout)["sealed"] is True
