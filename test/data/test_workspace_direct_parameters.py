"""Direct configuration edits retain the distinction between defaults and overrides."""

import json

import pytest

from chipcompiler.data import create_workspace, refresh_workspace_config, save_parameter
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.workspace.parameters import set_workspace_param, unset_workspace_param
from chipcompiler.tools.ecc_placeopt import build_step
from chipcompiler.tools.ecc_placeopt.config import (
    validate_workspace_placement_parameters,
    write_step_config,
)


@pytest.mark.parametrize("original", [None, ["_LVT"]])
def test_sg13g2_unset_restores_inherited_or_explicit_vt_suffixes(
    tmp_path, minimal_sg13g2_pdk_factory, default_sg13g2_parameters, gcd_rtl_file, original
):
    if original is not None:
        default_sg13g2_parameters["config_overrides"] = {"optimization": {"vt_suffixes": original}}
    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(gcd_rtl_file),
        pdk="sg13g2",
        parameters=default_sg13g2_parameters,
        pdk_root=str(minimal_sg13g2_pdk_factory(tmp_path / "pdk")),
    )
    assert workspace is not None
    step = build_step(workspace, "placement", None, gcd_rtl_file, step_directory=tmp_path / "step")
    schema = lookup_schema("timing_opt.vt_suffixes")
    assert schema is not None
    set_workspace_param(workspace, schema, ["_HVT"])
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)
    assert json.loads(write_step_config(workspace, step).read_text())["openroad_vt_suffixes"] == [
        "_HVT"
    ]

    restored = unset_workspace_param(workspace, schema)
    assert restored is not None and restored[0] == (original or [])
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)
    overrides = workspace.parameters.data.get("config_overrides", {}).get("optimization", {})
    assert overrides == ({"vt_suffixes": original} if original else {})
    assert json.loads(workspace.config["optimization"].read_text())["vt_suffixes"] == (
        original or []
    )
    validate_workspace_placement_parameters(workspace)
    placement = json.loads(write_step_config(workspace, step).read_text())
    if original is None:
        assert "openroad_vt_suffixes" not in placement
    else:
        assert placement["openroad_vt_suffixes"] == original

    set_workspace_param(workspace, schema, [])
    message = "openroad_vt_suffixes must contain at least one non-empty suffix"
    with pytest.raises(ValueError, match=message):
        validate_workspace_placement_parameters(workspace)
    workspace.parameters.data = {"config_overrides": {"optimization": {"vt_suffixes": []}}}
    with pytest.raises(ValueError, match=message):
        write_step_config(workspace, step)
