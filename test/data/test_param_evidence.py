"""Per-step parameter evidence: what fed a step, from where, and what the tool config holds."""

import json
from pathlib import Path
from typing import Any

from chipcompiler.data import create_workspace, load_workspace, save_parameter
from chipcompiler.data.config_params.floorplan import floorplan_mode_defaults
from chipcompiler.data.workspace import refresh_workspace_config
from chipcompiler.params import (
    EVIDENCE_FILE,
    PARAM_SOURCES_KEY,
    lookup_schema,
    update_workspace_param_value,
    write_step_parameter_evidence,
)
from chipcompiler.params.evidence import build_step_parameter_record
from chipcompiler.tools.ecc_placeopt import builder as placeopt_builder
from test.flow_fixture import current_flow_document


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
    workspace = load_workspace(str(tmp_path / "workspace"))
    assert workspace is not None
    workspace.flow.data = current_flow_document(
        {"name": name, "tool": "placeopt", "state": "Unstart"}
        for name in ("macro_placement", "placement", "cts", "routing")
    )
    return workspace


def _record(record: dict[str, Any], param: str) -> dict[str, Any]:
    return next(item for item in record["parameters"] if item["param"] == param)


def test_record_reports_value_default_and_source_per_layer(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(
        tmp_path,
        minimal_ics55_pdk_factory,
        {
            **default_ics55_parameters,
            PARAM_SOURCES_KEY: {"placement:place.cell_padding_sites": "cli"},
        },
    )
    schema = lookup_schema("place.target_density")
    assert schema is not None
    update_workspace_param_value(workspace, schema, 0.5, step="placement")
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)
    step = placeopt_builder.build_step(
        workspace, "placement", input_def=tmp_path / "in.def", input_verilog=tmp_path / "in.v"
    )
    placeopt_builder.write_step_config(workspace, step)

    record = build_step_parameter_record(workspace, "placement", "placeopt", step.directory)

    assert _record(record, "place.target_density") == {
        "param": "place.target_density",
        "value": 0.5,
        "default": 0.4,
        "source": "workspace",
    }
    assert _record(record, "place.cell_padding_sites")["source"] == "cli"
    assert _record(record, "place.stop_overflow")["source"] == "default"
    assert record["config"]["placeopt"]["target_density"] == 0.5


def test_record_covers_only_parameters_applicable_to_the_step(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)

    record = build_step_parameter_record(workspace, "cts", "placeopt")

    params = {item["param"] for item in record["parameters"]}
    assert {
        "cts.max_fanout",
        "legalization.num_threads",
        "timing_opt.hold_margin",
        "placeopt.sta_backend",
    } <= params
    assert "place.target_density" not in params
    assert record["config"]["cts"]["max_fanout"] == "32"


def test_floorplan_evidence_uses_mode_dependent_pdn_defaults(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)
    mode_schema = lookup_schema("floorplan.io_placer.mode")
    stripe_schema = lookup_schema("floorplan.pdn_generator.stripe")
    assert mode_schema is not None and stripe_schema is not None
    update_workspace_param_value(workspace, mode_schema, "io_cell")
    update_workspace_param_value(workspace, stripe_schema, [])
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)

    record = build_step_parameter_record(workspace, "pre_floorplan", "ecc")

    for key, default in floorplan_mode_defaults(workspace.pdk, "io_cell").items():
        is_stripe = key == "floorplan.pdn_generator.stripe"
        assert _record(record, key) == {
            "param": key,
            "value": [] if is_stripe else default,
            "default": default,
            "source": "workspace" if is_stripe else "default",
        }


def test_evidence_file_is_written_beside_the_step_files(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)
    step_directory = tmp_path / "step"
    step_directory.mkdir()
    step = type("Step", (), {"name": "cts", "tool": "placeopt"})()

    assert write_step_parameter_evidence(workspace, step, step_directory)

    written = json.loads((step_directory / EVIDENCE_FILE).read_text(encoding="utf-8"))
    assert (written["step"], written["tool"]) == ("cts", "placeopt")


def test_evidence_failure_never_raises(tmp_path) -> None:
    step = type("Step", (), {"name": "cts", "tool": "placeopt"})()

    assert write_step_parameter_evidence(object(), step, tmp_path) is False


def test_record_lists_only_configs_the_step_consumes(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    workspace = _workspace(tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters)

    record = build_step_parameter_record(workspace, "routing", "placeopt")

    assert set(record["config"]) == {"routing", "db", "optimization", "placeopt"}
    assert record["config"]["routing"]["RT.-bottom_routing_layer"] == "MET2"


def test_each_step_records_its_own_value_and_source(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
) -> None:
    schema = lookup_schema("place.random_seed")
    assert schema is not None
    workspace = _workspace(
        tmp_path,
        minimal_ics55_pdk_factory,
        {
            **default_ics55_parameters,
            "step_params": {"macro_placement": {"place.random_seed": 42}},
            PARAM_SOURCES_KEY: {"macro_placement:place.random_seed": "ecc.toml"},
        },
    )
    update_workspace_param_value(workspace, schema, 17, step="placement")

    records = {
        step: _record(build_step_parameter_record(workspace, step, "placeopt"), schema.param)
        for step in ("placement", "macro_placement")
    }

    assert records == {
        "placement": {
            "param": schema.param,
            "value": 17,
            "default": schema.default,
            "source": "workspace",
        },
        "macro_placement": {
            "param": schema.param,
            "value": 42,
            "default": schema.default,
            "source": "ecc.toml",
        },
    }
