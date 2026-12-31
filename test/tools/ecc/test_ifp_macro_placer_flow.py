"""Protect automatic iFP placement from pre-floorplan through the unchanged handoff."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccStep, Workspace
from chipcompiler.data.parameter import get_parameters
from chipcompiler.data.workspace import init_workspace_config, refresh_workspace_config
from chipcompiler.rtl2gds.builder import build_flow_range
from chipcompiler.tools import ecc, eda
from chipcompiler.tools.ecc import runner
from chipcompiler.utility import json_read
from test.flow_fixture import current_flow_document

PROTECTION = {"adaptive_halo_spacing", "dynamic_halo", "sole_layer_blockage"}


@pytest.fixture
def native(monkeypatch):
    module = Mock(spec=ecc.ECCToolsModule)
    monkeypatch.delenv("ECOS_CRASH_PIPE_FD", raising=False)
    module.get_ecc.return_value.install_crash_handler.return_value = True
    module.run_macro_placement.return_value = True
    module.tcl_save.side_effect = lambda path: path.write_text("placeInstance ram 1 2 R0\n")
    monkeypatch.setattr(runner, "save_data", Mock(return_value=True))
    monkeypatch.setattr(runner, "run_analysis", Mock())
    return module


def _workspace(directory):
    workspace = Workspace(directory=directory, parameters=get_parameters("ics55"))
    init_workspace_config(workspace)
    return workspace


def _floorplan_flow(workspace, *, skip=()):
    flow = build_flow_range("pre_floorplan", "post_floorplan", skip=skip)
    workspace.flow.data = current_flow_document(
        {"name": name.value, "tool": tool, "state": state.value} for name, tool, state in flow
    )
    return flow


def test_default_ifp_floorplan_flow(tmp_path, monkeypatch, native):
    placeopt = Mock(side_effect=AssertionError("default iFP invoked PlaceOpt"))
    monkeypatch.setattr("chipcompiler.tools.ecc_placeopt.runner.run_macro_placement", placeopt)
    workspace = _workspace(tmp_path)
    shared = workspace.config["floorplan"]
    static = json_read(shared)["macro_placer"]
    flow = _floorplan_flow(workspace)
    assert [(name, tool) for name, tool, _ in flow] == [
        ("pre_floorplan", "ecc"),
        ("macro_placement", "ecc"),
        ("post_floorplan", "ecc"),
    ]

    for name, tool, _ in flow:
        step = eda.create_step(workspace, name.value, tool, None, None, initialize_config=True)
        assert isinstance(step, EccStep) and step.tool == "ecc"
        # Capture the config after the step sets its temp directory.
        original = shared.read_bytes()
        assert ecc.run_step(workspace, step, native)
        assert shared.read_bytes() == original
        assert json_read(shared)["macro_placer"] == static

    native.run_simple_fp.assert_called_once_with()
    native.run_macro_placement.assert_called_once_with()
    native.tcl_save.assert_called_once_with(workspace.config["macro_location"])
    native.run_fp.assert_called_once_with()
    pre, macro, post = [Path(call.kwargs["config"]) for call in native.init_fp.call_args_list]
    assert (pre.name, macro.name, post.name) == (
        "floorplan_ecc_simple.json",
        "floorplan_ecc_macro.json",
        "floorplan_ecc_post.json",
    )
    for path, location in ((pre, ""), (macro, ""), (post, str(workspace.config["macro_location"]))):
        placer = json_read(path)["macro_placer"]
        assert all(placer[key] is True for key in PROTECTION)
        assert placer["macro_routing_halo"] == 0.0
        assert placer["file_path"] == location


@pytest.mark.parametrize("use_ledger", [True, False])
def test_skipped_macro_placement_keeps_both_floorplans_static(tmp_path, native, use_ledger):
    workspace = _workspace(tmp_path)
    if use_ledger:
        _floorplan_flow(workspace, skip=("macro_placement",))
    else:
        workspace.parameters.data["_flow"] = {"skip_steps": ["macro_placement"]}

    for name in ("pre_floorplan", "post_floorplan"):
        step = eda.create_step(workspace, name, "ecc", None, None, initialize_config=True)
        assert isinstance(step, EccStep)
        assert ecc.run_step(workspace, step, native)

    pre, post = [Path(call.kwargs["config"]) for call in native.init_fp.call_args_list]
    for path in (pre, post):
        placer = json_read(path)["macro_placer"]
        assert PROTECTION.isdisjoint(placer)
        assert placer["macro_routing_halo"] == 3.0


@pytest.mark.parametrize(
    "macro",
    [
        {"manual_placement": True},
        {"placements": [{"instance": "ram", "x": 5, "y": 6, "orientation": "R0"}]},
        {"engine": "placeopt"},
    ],
    ids=["manual", "placements", "placeopt"],
)
def test_pre_floorplan_without_automatic_ifp_keeps_static_halo(tmp_path, native, macro):
    workspace = _workspace(tmp_path)
    workspace.parameters.data["macro"] = macro
    step = eda.create_step(workspace, "pre_floorplan", "ecc", None, None, initialize_config=True)
    assert isinstance(step, EccStep)
    shared = workspace.config["floorplan"]
    original = shared.read_bytes()

    assert ecc.run_step(workspace, step, native)

    assert shared.read_bytes() == original
    simple = shared.with_stem("floorplan_ecc_simple")
    native.init_fp.assert_called_once_with(config=str(simple))
    placer = json_read(simple)["macro_placer"]
    assert PROTECTION.isdisjoint(placer)
    assert placer["macro_routing_halo"] == 3.0
    assert placer["file_path"] == ""


@pytest.mark.parametrize("success", [True, False])
def test_placeopt_macro_placement_owns_design_publication(tmp_path, monkeypatch, native, success):
    workspace = _workspace(tmp_path)
    workspace.parameters.data["macro"] = {"engine": "placeopt"}
    step = eda.create_step(workspace, "macro_placement", "ecc", None, None, initialize_config=True)
    assert isinstance(step, EccStep)
    save = Mock()
    monkeypatch.setattr(runner, "save_data", save)
    placeopt = Mock(return_value=success)
    monkeypatch.setattr("chipcompiler.tools.ecc_placeopt.runner.run_macro_placement", placeopt)

    assert ecc.run_step(workspace, step, native) is success

    placeopt.assert_called_once_with(workspace, step, native)
    native.run_macro_placement.assert_not_called()
    native.tcl_save.assert_not_called()
    save.assert_not_called()


def test_manual_macro_placement_preserves_static_floorplan(tmp_path, native):
    workspace = _workspace(tmp_path)
    shared = workspace.config["floorplan"]
    tcl = workspace.config["macro_location"]
    static = json_read(shared)["macro_placer"]
    assert PROTECTION.isdisjoint(static)
    assert static["macro_routing_halo"] == 3.0
    post = eda.create_step(workspace, "post_floorplan", "ecc", None, None)
    assert post is not None

    def assert_static_post():
        native.init_fp.reset_mock()
        assert eda._run_step(workspace, post, native).status == "ok"
        native.init_fp.assert_called_once_with(config=str(shared))
        assert json_read(shared)["macro_placer"] == static | {"file_path": str(tcl)}

    assert_static_post()

    macro = eda.create_step(workspace, "macro_placement", "ecc", None, None)
    assert macro is not None
    assert eda._run_step(workspace, macro, native).status == "ok"
    native.tcl_save.assert_called_once_with(tcl)
    tcl.write_text("placeInstance ram 3 4 R0\n")
    assert_static_post()

    workspace.parameters.data["macro"] = {
        "placements": [{"instance": "ram", "x": 5, "y": 6, "orientation": "R0"}]
    }
    refresh_workspace_config(workspace)
    assert eda._run_step(workspace, macro, native).status == "ok"
    native.run_macro_placement.assert_called_once_with()
    assert_static_post()
    guard = native.get_ecc.return_value.install_crash_handler
    guard.assert_called_once()
    assert guard.call_args.args == ("", True)
