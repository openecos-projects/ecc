"""Floorplan protection follows an unchanged automatic iFP placement."""

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler import tools
from chipcompiler.data import EccStep, Workspace
from chipcompiler.data.parameter import get_parameters
from chipcompiler.data.workspace import init_workspace_config, refresh_workspace_config
from chipcompiler.rtl2gds.builder import build_flow_range
from chipcompiler.tools import ecc, eda
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility import json_read

PROTECTION = {"adaptive_halo_spacing", "dynamic_halo", "sole_layer_blockage"}


@pytest.fixture
def native(monkeypatch):
    module = Mock(spec=EccDbModule)
    module.eccdb_database = Mock()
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


def test_default_ifp_floorplan_flow(tmp_path, monkeypatch, native):
    # Clear cached DreamPlace modules to test the import guard.
    packages = ("chipcompiler.tools.ecc_dreamplace", "dreamplace")
    monkeypatch.delattr(tools, "ecc_dreamplace", raising=False)
    for name in tuple(sys.modules):
        if any(name == package or name.startswith(package + ".") for package in packages):
            monkeypatch.delitem(sys.modules, name)

    class BlockDreamPlace:
        def find_spec(self, fullname, path, target=None):
            if fullname in packages:
                pytest.fail(f"Unexpected DreamPlace import: {fullname}")

    monkeypatch.setattr(sys, "meta_path", [BlockDreamPlace(), *sys.meta_path])
    workspace = _workspace(tmp_path)
    shared = workspace.config["floorplan"]
    static = json_read(shared)["macro_placer"]
    flow = build_flow_range("pre_floorplan", "post_floorplan")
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
    assert json_read(pre)["macro_placer"] == static
    assert (macro.name, post.name) == ("floorplan_ecc_macro.json", "floorplan_ecc_post.json")
    for path, location in ((macro, ""), (post, str(workspace.config["macro_location"]))):
        placer = json_read(path)["macro_placer"]
        assert all(placer[key] is True for key in PROTECTION)
        assert placer["macro_routing_halo"] == 0.0
        assert placer["file_path"] == location


def test_manual_macro_placement_preserves_static_floorplan(tmp_path, native, monkeypatch):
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
    apply = Mock()
    monkeypatch.setattr("chipcompiler.tools.ecc.macro_placement.apply_manual_placements", apply)
    assert eda._run_step(workspace, macro, native).status == "ok"
    module_guard = native.get_ecc.return_value.install_crash_handler
    module_guard.assert_called_once()
    assert module_guard.call_args.args == ("", True)
    apply.assert_called_once_with(
        native.eccdb_database, workspace.parameters.data["macro"]["placements"]
    )
    native.run_macro_placement.assert_called_once_with()
    assert_static_post()


@pytest.mark.parametrize("reason", ["manual_tcl_only", "save_failed"])
def test_failed_macro_placement_preserves_previous_handoff(tmp_path, native, monkeypatch, reason):
    from chipcompiler.data.workspace.macro_location import (
        ifp_macro_placement_provenance_path,
        record_ifp_macro_placement_provenance,
    )

    workspace = _workspace(tmp_path)
    step = eda.create_step(workspace, "macro_placement", "ecc", None, None)
    assert isinstance(step, EccStep)
    tcl = workspace.config["macro_location"]
    tcl.write_text("placeInstance ram 9 8 R90\n")
    record_ifp_macro_placement_provenance(workspace)
    sidecar = ifp_macro_placement_provenance_path(workspace)
    assert sidecar is not None
    before = tcl.read_bytes(), sidecar.read_bytes()
    if reason == "manual_tcl_only":
        workspace.parameters.data["macro"] = {"manual_placement": True}
    else:
        monkeypatch.setattr(runner, "save_data", Mock(return_value=False))

    assert not runner.run_macro_placement(workspace, step, native)
    if reason == "manual_tcl_only":
        native.run_macro_placement.assert_not_called()
    assert (tcl.read_bytes(), sidecar.read_bytes()) == before
