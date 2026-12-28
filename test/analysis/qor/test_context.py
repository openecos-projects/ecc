"""The legacy report should identify the same settings as the parameter preview."""

from pathlib import Path

import pytest

from chipcompiler.analysis.qor.loader import load_workspace_qor_inputs
from chipcompiler.data.workspace.config import load_workspace_config, save_workspace_config
from chipcompiler.data.workspace.paths import workspace_config_paths
from test.analysis.qor.helpers import FULL_FLOW, make_loader_workspace, write_json


@pytest.fixture
def workspace_with_initial_settings(tmp_path):
    ws = make_loader_workspace(tmp_path, FULL_FLOW)
    write_json(
        Path(ws.directory) / "home/cli-param-overrides.json",
        {"floorplan.core_util": 0.73, "timing_opt.hold_margin": 0.11, "cts.max_fanout": 19},
    )
    return ws


def _settings(ws):
    inputs = load_workspace_qor_inputs(ws)
    return (
        inputs.current_core_util_param,
        inputs.current_hold_margin,
        inputs.current_cts_max_fanout,
    )


def test_settings_follow_workspace_edits_including_explicit_zero(workspace_with_initial_settings):
    ws = workspace_with_initial_settings
    assert _settings(ws) == (0.73, 0.11, 19)
    paths = workspace_config_paths(ws.directory)
    write_json(paths["optimization"], {"hold_stage": {"hold_margin": 0.04}})
    write_json(paths["cts"], {"max_fanout": "23"})
    assert _settings(ws) == (0.73, 0.04, 23)

    parameters = load_workspace_config(ws.directory)
    parameters["core"] = {"utilitization": 0.42}
    parameters["config_overrides"] = {
        "optimization": {"hold_stage": {"hold_margin": 0.0}},
        "cts": {"max_fanout": 14},
    }
    assert save_workspace_config(ws.directory, parameters)
    assert _settings(ws) == (0.42, 0.0, 14)


def test_invalid_current_value_is_not_replaced_by_an_old_cli_value(workspace_with_initial_settings):
    ws = workspace_with_initial_settings
    parameters = load_workspace_config(ws.directory)
    parameters["core"] = {"utilitization": False}
    parameters["config_overrides"] = {"cts": {"max_fanout": "wrong"}}
    assert save_workspace_config(ws.directory, parameters)
    assert _settings(ws) == (None, 0.11, None)
