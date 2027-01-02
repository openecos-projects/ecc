"""Replay disable env var and headless default gating tests."""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.replay.capture import (
    anchor_native_capture,
    atomic_json,
    capture_native,
    capture_step,
    capture_subflow,
    read_settings,
)
from chipcompiler.replay.events import analysis_event, export_phase
from chipcompiler.tools.ecc.headless import headless_requested


@pytest.fixture
def execution(tmp_path):
    workspace = SimpleNamespace(directory=tmp_path, parameters=SimpleNamespace(data={}))
    step = SimpleNamespace(
        name="placement",
        tool="placeopt",
        output=SimpleNamespace(geometry=tmp_path / "placement_placeopt/output/geometry"),
    )
    return workspace, step


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_env_disable_replay_overrides_settings_and_skips_capture(execution, monkeypatch, value):
    workspace, step = execution
    workspace.parameters.data["replay"] = {"enabled": True}
    root = step.output.geometry / "replay"
    atomic_json(root / "manifest.json", {"status": "complete", "attempt_id": "old"})
    monkeypatch.setenv("ECC_DISABLE_REPLAY", value)

    assert read_settings(workspace) is False
    with capture_step(workspace, step) as outcome:
        assert "ECC_REPLAY_CAPTURE_DIR" not in os.environ
        outcome["ok"] = True

    assert json.loads((root / "manifest.json").read_text())["status"] == "stale"
    assert not (root / "attempts").exists()


def test_env_disable_replay_false_keeps_replay_enabled(execution, monkeypatch):
    workspace, _ = execution
    monkeypatch.setenv("ECC_DISABLE_REPLAY", "0")
    assert read_settings(workspace) is True


def test_env_disable_replay_short_circuits_direct_capture_hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_DISABLE_REPLAY", "1")
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.setenv("ECC_GEOMETRY_MODE", "headless")

    module = Mock()
    capture_native(module)
    capture_subflow("run", "Success")
    assert anchor_native_capture() is None
    analysis_event("phase", "subflow")
    with export_phase("lib", str(tmp_path / "out.lib")):
        pass

    module.ecc.replay_geometry.assert_not_called()
    assert list(tmp_path.iterdir()) == []
    assert headless_requested() is True


def test_headless_mode_defaults_replay_off_unless_explicitly_enabled(execution, monkeypatch):
    workspace, _ = execution
    monkeypatch.delenv("ECC_DISABLE_REPLAY", raising=False)
    monkeypatch.setenv("ECC_GEOMETRY_MODE", "headless")

    assert read_settings(workspace) is False
    workspace.parameters.data["replay"] = {"enabled": True}
    assert read_settings(workspace) is True
    monkeypatch.setenv("ECC_DISABLE_REPLAY", "1")
    assert read_settings(workspace) is False
