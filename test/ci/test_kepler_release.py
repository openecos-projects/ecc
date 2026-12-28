"""Verify the actual CI install step against a local release-shaped archive."""

import hashlib
import os
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest
import yaml

GITHUB = Path(__file__).parents[2] / ".github"


@pytest.mark.parametrize("mismatch", [None, "SHA256", "VERSION", "GIT_COMMIT"])
def test_kepler_release_install(tmp_path, mismatch):
    pin = tomllib.loads((GITHUB / "revision.toml").read_text())["kepler-formal"]
    action = yaml.safe_load((GITHUB / "actions/setup-kepler-formal/action.yml").read_text())
    verify = next(step for step in action["runs"]["steps"] if step.get("id") == "verify")
    launcher = tmp_path / "kepler-formal-wrapper"
    launcher.write_text(
        "#!/bin/sh\n"
        'test "$1" = --version || exit 1\n'
        f"echo 'kepler-formal version: {pin['version']}'\n"
        f"echo 'kepler-formal git hash: {pin['git_commit']}'\n"
    )
    launcher.chmod(0o755)
    archive = tmp_path / pin["archive"]
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(launcher, arcname="release/kepler-formal")

    path, env = tmp_path / "path", tmp_path / "env"
    inputs = {
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(env),
        "GITHUB_PATH": str(path),
        "ARCHIVE": archive.name,
        "SHA256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "GIT_COMMIT": pin["git_commit"],
        "VERSION": pin["version"],
        "LAUNCHER": pin["root_marker"],
    }
    if mismatch:
        inputs[mismatch] = "0" * len(inputs[mismatch])
    result = subprocess.run(["bash", "-c", verify["run"]], env={**os.environ, **inputs})
    root = tmp_path / "kepler-formal"
    if mismatch:
        assert result.returncode != 0
        assert not path.exists() and not env.exists()
        if mismatch == "SHA256":
            assert not root.exists()
    else:
        result.check_returncode()
        assert path.read_text() == f"{root}\n"
        assert env.read_text() == f"CHIPCOMPILER_KEPLER_FORMAL_ROOT={root}\n"
