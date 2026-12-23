import os
import shutil
import subprocess
import sys
import sysconfig
import venv
import zipfile
from pathlib import Path

import pytest

from chipcompiler.cli.core.docs import GUIDE_STEMS, guide_filename

REPO_ROOT = Path(__file__).parents[2]


@pytest.fixture(scope="module")
def wheel(tmp_path_factory):
    if shutil.which("uv") is None:
        pytest.skip("uv is required to build the wheel")
    wheel_dir = tmp_path_factory.mktemp("dist")
    subprocess.run(
        ["uv", "build", "--offline", "--wheel", "--out-dir", str(wheel_dir)],
        cwd=REPO_ROOT,
        check=True,
    )
    return next(wheel_dir.glob("ecc-*.whl"))


def test_wheel_ships_all_doc_guides_and_gcd_example(wheel):
    with zipfile.ZipFile(wheel) as archive:
        distribution, version, _ = wheel.name.split("-", 2)
        data = f"{distribution}-{version}.data/data"
        for topic in GUIDE_STEMS:
            for lang in ("en", "cn"):
                path = f"guides/{guide_filename(topic, lang)}"
                assert archive.read(f"{data}/{path}") == (REPO_ROOT / "docs" / path).read_bytes()
        example = "examples/gcd/gcd.v"
        assert archive.read(f"{data}/{example}") == (REPO_ROOT / "docs" / example).read_bytes()
        assert not any("agent-guide" in name for name in archive.namelist())


@pytest.mark.parametrize("layout", ["extracted", "sysconfig", "nix"])
def test_wheel_cli_resources(wheel, tmp_path, layout):
    prefix = tmp_path / "prefix"
    python = Path(sys.executable)
    if layout == "extracted":
        site = tmp_path / "site"
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(site)
    else:
        # A Nix package has its own data prefix, separate from the interpreter.
        if layout == "sysconfig":
            venv.EnvBuilder(symlinks=True).create(prefix)
            python = prefix / "bin/python"
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--offline",
                "--no-deps",
                "--python",
                str(python),
                "--prefix",
                str(prefix),
                str(wheel),
            ],
            check=True,
        )
        site = next(prefix.glob("lib/python*/site-packages"))

    def run(*args):
        return subprocess.run(
            [
                str(python),
                "-c",
                "import sys, chipcompiler; "
                "from pathlib import Path; "
                "assert Path(chipcompiler.__file__).is_relative_to(sys.argv[1]); "
                "from chipcompiler.cli.main import run; "
                "raise SystemExit(run(sys.argv[2:]))",
                str(site),
                *args,
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join([str(site), sysconfig.get_path("purelib")]),
            },
            stdout=subprocess.PIPE,
            check=True,
        ).stdout

    assert (
        run("doc", "config", "--plain")
        == (REPO_ROOT / "docs/guides/ecc-config-ref.en.md").read_bytes()
    )
    assert (
        run("doc", "tuning", "--lang", "cn", "--plain")
        == (REPO_ROOT / "docs/guides/project-tuning.md").read_bytes()
    )
    target = tmp_path / "packaged-gcd"
    run("init", str(target), "--example", "gcd")
    assert (target / "rtl/gcd.v").read_bytes() == (
        REPO_ROOT / "docs/examples/gcd/gcd.v"
    ).read_bytes()
