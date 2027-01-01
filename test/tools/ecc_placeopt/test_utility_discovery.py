import json
import os
import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

from chipcompiler.diagnostics.core.model import ToolInvocationError
from chipcompiler.tools.ecc_placeopt import utility
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities
from test.tools.managed import completed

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


def test_sanitized_env_strips_loader_python_and_parent_channels(parent_env):
    base = {**parent_env, "PATH": "/bin"}
    extra = {"CUSTOM": "keep", "LD_PRELOAD": "/override.so"}
    assert utility.sanitized_subprocess_env(base, extra) == {"PATH": "/bin", "CUSTOM": "keep"}
    assert base == {**parent_env, "PATH": "/bin"}


@pytest.fixture
def probe_runner(monkeypatch, managed):
    factory = Mock(return_value=managed)
    monkeypatch.setattr(utility, "ProcessManagedToolRunner", factory)
    return factory


@pytest.mark.parametrize(
    ("version", "value", "expected"),
    [
        ("0.1.0", True, True),
        ("0.2.0", False, False),
        ("0.1.0", "true", False),
        ("0.2.0", "false", True),
        ("0.1.99", 1, False),
        ("0.2", None, True),
        ("0.10.0", 0, True),
        ("development", "true", False),
    ],
)
def test_setup_temperature_only_booleans_override_version(
    installed_binary, version, value, expected
):
    manifest = installed_binary.parents[1] / "share/ecc-placeopt/build-manifest.json"
    data = {"version": version, "supports_post_gr_setup_temp_c": value}
    manifest.write_text(json.dumps(data))
    assert utility.probe_capabilities().supports_post_gr_setup_temp_c is expected


def test_manifest_takes_precedence_over_version_probe(installed_binary, probe_runner):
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
        supports_post_gr_setup_temp_c=True,
        profile="fast",
        ecc_tools_commit="abc",
        cuda_enabled=True,
    )
    probe_runner.assert_not_called()


@pytest.mark.parametrize(
    ("line", "version", "cuda", "supports_temp"),
    [
        ("ecc-placeopt 2.7.1-rc.2 CUDA=on", "2.7.1-rc.2", True, True),
        ("build 3.0.4 CUDA=off", "3.0.4", False, True),
        ("ecc-placeopt 0.2.0", "0.2.0", False, True),
        ("ecc-placeopt 0.2.0-rc.1", "0.2.0-rc.1", False, False),
        ("ecc-placeopt 0.2.0.dev1", "0.2.0.dev1", False, False),
        ("ecc-placeopt 0.1.0", "0.1.0", False, False),
        ("unknown build", "unknown", False, False),
    ],
)
def test_version_probe(
    binary, monkeypatch, parent_env, probe_runner, line, version, cuda, supports_temp
):
    for key, value in parent_env.items():
        monkeypatch.setenv(key, value)

    def invoke(spec):
        report = completed(spec)
        report.stdout_log_path.write_text(line + "\n", encoding="utf-8")
        return report

    runner = probe_runner.return_value
    runner.invoke.side_effect = invoke
    assert utility.probe_capabilities() == PlaceOptCapabilities(
        version=version, cuda_enabled=cuda, supports_post_gr_setup_temp_c=supports_temp
    )
    probe_runner.assert_called_once_with(merge_stderr=False, stdin_devnull=True)
    runner.invoke.assert_called_once()
    (spec,) = runner.invoke.call_args.args
    assert spec.argv == (str(binary), "--version")
    assert spec.inherit_env is False
    assert parent_env.keys().isdisjoint(spec.env)
    assert spec.cwd == spec.log_dir
    assert spec.tool_result_path == spec.cwd / "tool-result.v1.json"
    assert not spec.cwd.exists()


def test_absent_runtime_has_safe_defaults(probe_runner):
    assert utility.probe_capabilities() == PlaceOptCapabilities()
    probe_runner.assert_not_called()


@pytest.mark.parametrize("failure", ["timeout", "nonzero", "missing_log"])
def test_unresponsive_version_probe_is_safe(binary, probe_runner, failure):
    def invoke(spec):
        report = completed(spec, code=1 if failure == "nonzero" else 0)
        if failure != "missing_log":
            report.stdout_log_path.write_text("ecc-placeopt 1.2.3 CUDA=on")
        return replace(report, timed_out=failure == "timeout")

    probe_runner.return_value.invoke.side_effect = invoke
    assert utility.probe_capabilities(binary) == PlaceOptCapabilities()


@pytest.mark.parametrize("error", [OSError(), ToolInvocationError("tool.failed", "probe failed")])
def test_version_probe_invocation_error_is_safe(binary, probe_runner, error):
    probe_runner.return_value.invoke.side_effect = error
    assert utility.probe_capabilities(binary) == PlaceOptCapabilities()
