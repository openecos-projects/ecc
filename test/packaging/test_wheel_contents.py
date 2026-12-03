import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required to build the wheel")
def test_wheel_ships_all_doc_guides_and_gcd_example(tmp_path):
    wheel_dir = tmp_path / "dist"
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    )

    wheel = next(wheel_dir.glob("ecc-*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        for stem in ("config-ref", "user-guide", "tutorial"):
            for lang in ("en", "cn"):
                assert f"chipcompiler/docs/ecc-{stem}.{lang}.md" in names
        assert "chipcompiler/docs/examples/gcd/gcd.v" in names
        expected_gcd = (REPO_ROOT / "docs/examples/gcd/gcd.v").read_bytes()
        assert archive.read("chipcompiler/docs/examples/gcd/gcd.v") == expected_gcd
        unpacked = tmp_path / "site"
        archive.extractall(unpacked)

    target = tmp_path / "packaged-gcd"
    env = {**os.environ, "PYTHONPATH": str(unpacked)}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from chipcompiler.cli.main import run; "
            "raise SystemExit(run(['init', sys.argv[1], '--example', 'gcd']))",
            str(target),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (target / "rtl/gcd.v").read_bytes() == expected_gcd
