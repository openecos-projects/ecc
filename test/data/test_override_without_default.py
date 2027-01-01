"""A workspace override of a parameter whose default is null (#598)."""

from pathlib import Path
from typing import Any

from chipcompiler.data import create_workspace, load_workspace, save_parameter
from chipcompiler.params import (
    lookup_schema,
    unset_workspace_param,
    update_workspace_param_value,
    workspace_param_diff,
    workspace_param_value,
)
from test.flow_fixture import current_flow_document

PARAM = "place.buffering_fixed_bsu_index"


def _load(tmp_path: Path) -> Any:
    workspace = load_workspace(str(tmp_path / "workspace"))
    assert workspace is not None
    workspace.flow.data = current_flow_document(
        {"name": name, "tool": "placeopt", "state": "Unstart"}
        for name in ("macro_placement", "placement")
    )
    return workspace


def _workspace(tmp_path: Path, minimal_ics55_pdk_factory: Any, parameters: dict) -> Any:
    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=parameters,
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    return _load(tmp_path)


def _schema():
    schema = lookup_schema(PARAM)
    assert schema is not None
    assert schema.default is None
    return schema


def test_the_override_survives_the_parameter_file_and_can_be_unset(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters, capsys
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)
    schema = _schema()
    assert workspace_param_value(workspace, schema, step="placement") is None

    update_workspace_param_value(workspace, schema, 2, step="placement")
    capsys.readouterr()
    assert save_parameter(workspace.parameters)

    # TOML has no null, and the writer must not have to drop one.
    output = capsys.readouterr()
    assert "dropping null value" not in output.out + output.err
    reloaded = _load(tmp_path)
    assert workspace_param_diff(reloaded) == [
        {"key": PARAM, "step": "placement", "stored": False, "value": 2, "baseline": None}
    ]

    assert unset_workspace_param(reloaded, schema, "placement") == (None, "placement")

    assert workspace_param_diff(reloaded) == []
    assert workspace_param_value(reloaded, schema, step="placement") is None


def test_a_second_set_keeps_the_original_baseline(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)
    schema = _schema()
    update_workspace_param_value(workspace, schema, 2, step="placement")
    assert save_parameter(workspace.parameters)
    reloaded = _load(tmp_path)

    update_workspace_param_value(reloaded, schema, 3, step="placement")

    (record,) = workspace_param_diff(reloaded)
    assert (record["value"], record["baseline"]) == (3, None)


def test_a_record_with_neither_value_nor_baseline_is_not_an_override(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)
    workspace.parameters.data["workspace_param_overrides"] = [{"key": PARAM, "step": "placement"}]

    assert workspace_param_diff(workspace) == []
