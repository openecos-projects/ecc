import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc_placeopt import utility
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities

pytestmark = pytest.mark.usefixtures("isolated_runtime")


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    path.chmod(0o755)
    return path


def test_discovery_precedence_and_fallthrough(tmp_path, monkeypatch):
    direct = _executable(tmp_path / "custom")
    monkeypatch.setenv("ECC_PLACEOPT_BINARY", str(direct))
    candidates = [direct]
    for key, root in (
        ("CHIPCOMPILER_ECC_PLACEOPT_ROOT", "install"),
        ("CHIPCOMPILER_RUNTIME_ROOT", "runtime"),
        ("ECOS_RUNTIME_ROOT", "ecos"),
    ):
        monkeypatch.setenv(key, str(tmp_path / root))
        prefix = tmp_path / root if root == "install" else tmp_path / root / "ecc-placeopt"
        candidates.append(_executable(prefix / "bin/ecc-placeopt"))
    candidates.append(_executable(tmp_path / "path/bin/ecc-placeopt"))
    for path in candidates:
        assert utility.find_placeopt_binary() == path
        assert utility.get_placeopt_command() == [str(path)]
        assert utility.find_placeopt_root() == path.parents[1]
        path.chmod(0o644)
    assert not utility.is_eda_exist()
    assert utility.get_placeopt_command() == []


@pytest.mark.parametrize("source", ["sys", "env"])
@pytest.mark.parametrize("method", ["direct", "path", "symlink"])
def test_bundle_binary_is_never_selected(tmp_path, monkeypatch, source, method):
    bundle = tmp_path / "frozen"
    hidden = _executable(bundle / "bin/ecc-placeopt")
    if source == "sys":
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    else:
        monkeypatch.setenv("_MEIPASS", str(bundle))
    outside = tmp_path / "frozen-external/bin/ecc-placeopt"
    search = [str(outside.parent)]
    if method == "path":
        search.insert(0, str(hidden.parent))
    else:
        if method == "symlink":
            link = tmp_path / "link"
            link.symlink_to(hidden)
            hidden = link
        monkeypatch.setenv("ECC_PLACEOPT_BINARY", str(hidden))
    monkeypatch.setenv("PATH", os.pathsep.join(search))
    assert utility.find_placeopt_binary() is None
    _executable(outside)
    assert utility.find_placeopt_binary() == outside


def test_sanitized_env_restores_loader_and_removes_bundle_and_parent_channels(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "bundle"
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    clean = str(tmp_path / "bundle-other")
    mixed = os.pathsep.join((str(bundle / "libs"), clean, str(bundle)))
    base = {
        "LD_LIBRARY_PATH": "/injected",
        "LD_LIBRARY_PATH_ORIG": mixed,
        "DYLD_LIBRARY_PATH": mixed,
        "PYTHONPATH": mixed,
        "PYTHONHOME": str(bundle),
        "ECOS_TOOL_RESULT_PATH": "parent",
        "ECOS_TOOL_RESULT_DIR_FD": "42",
        "ECOS_TOOL_RESULT_FILENAME": "old.json",
    }
    assert utility.sanitized_subprocess_env(base, {"CUSTOM": "keep"}) == {
        "LD_LIBRARY_PATH": clean,
        "DYLD_LIBRARY_PATH": clean,
        "PYTHONPATH": clean,
        "CUSTOM": "keep",
    }
    assert base["LD_LIBRARY_PATH_ORIG"] == mixed


def test_manifest_takes_precedence_over_version_probe(installed_binary, monkeypatch):
    run = Mock(side_effect=AssertionError("unnecessary version probe"))
    monkeypatch.setattr(subprocess, "run", run)
    manifest = installed_binary.parents[1] / "share/ecc-placeopt/build-manifest.json"
    manifest.write_text(
        '{"version":"1.8.2","sta_backends":["opensta","ista_inc"],'
        '"supports_clock_policy":true,"supports_progress_jsonl":true,'
        '"profile":"fast","ecc_tools_commit":"abc","cuda_enabled":true}'
    )
    assert utility.probe_capabilities() == PlaceOptCapabilities(
        version="1.8.2",
        sta_backends=("opensta", "ista_inc"),
        opensta_linked=True,
        supports_clock_policy=True,
        supports_progress_jsonl=True,
        profile="fast",
        ecc_tools_commit="abc",
        cuda_enabled=True,
    )
    run.assert_not_called()


@pytest.mark.parametrize(
    ("line", "version", "cuda"),
    [
        ("ecc-placeopt 2.7.1-rc.2 CUDA=on", "2.7.1-rc.2", True),
        ("build 3.0.4 CUDA=off", "3.0.4", False),
        ("unknown build", "unknown", False),
    ],
)
def test_version_probe(binary, monkeypatch, line, version, cuda):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=line))
    monkeypatch.setattr(subprocess, "run", run)
    assert utility.probe_capabilities() == PlaceOptCapabilities(version=version, cuda_enabled=cuda)
    run.assert_called_once()
    assert run.call_args.args == ([str(binary), "--version"],)


def test_absent_runtime_has_safe_defaults(monkeypatch):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    assert utility.probe_capabilities() == PlaceOptCapabilities()
    run.assert_not_called()


def test_unresponsive_version_probe_is_safe(binary, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("probe", 5)))
    assert utility.probe_capabilities(binary) == PlaceOptCapabilities()
