import json
from collections import Counter
from copy import deepcopy

import pytest

from chipcompiler.data.config_params.placeopt_governance import (
    LEGACY_PARAM_GOVERNANCE,
    classify_parameter,
    validate_placeopt_explicit_parameters,
)
from chipcompiler.data.parameter_schema import list_schemas
from chipcompiler.tools.ecc_placeopt import config


def test_governance_covers_public_legacy_schemas_and_enforces_each_class():
    legacy = {
        s.param
        for s in list_schemas()
        if s.param.startswith(("place.", "legalization.", "timing_opt."))
    }
    assert Counter(key.split(".")[0] for key in legacy) == {
        "place": 201,
        "legalization": 6,
        "timing_opt": 8,
    }
    assert LEGACY_PARAM_GOVERNANCE.keys() == legacy
    classes = set()
    for key in legacy:
        record = classify_parameter(key)
        assert record is not None and record.param == key
        classes.add(record.governance_class)
        errors = validate_placeopt_explicit_parameters({key: 1})
        if record.governance_class in {"unsupported", "legacy_only"}:
            assert len(errors) == 1 and key in errors[0] and record.reason in errors[0]
        else:
            assert errors == []
    assert classes == {"native", "translated", "profile_only", "legacy_only", "unsupported"}


@pytest.mark.parametrize("workspace", ["", "v2"], indirect=True, ids=["defaults", "ics55-v2"])
def test_inherited_templates_are_valid_even_with_retired_settings(workspace, step):
    base = json.loads(workspace.config["placeopt"].read_text())
    opt = json.loads(workspace.config["optimization"].read_text())
    assert {"buffering_continuous_steps", "diff_sizing_continuous_steps"} <= base.keys()
    assert config.effective_config_path(workspace, step) == workspace.config["placeopt"]
    config.validate_workspace_placement_parameters(workspace)
    path = config.write_step_config(workspace, step)
    assert config.effective_config_path(workspace, step) == path
    assert json.loads((path.parent / "optimization.json").read_text()) == opt


@pytest.mark.parametrize(
    ("key", "classification"),
    [
        ("place.buffering_continuous_steps", "unsupported"),
        ("place.diff_sizing_continuous_steps", "legacy-only"),
    ],
)
@pytest.mark.parametrize("scope", ["workspace", "step", "patch", "record"])
def test_explicit_setting_rejected_even_when_equal_to_baseline(
    workspace, step, key, classification, scope
):
    field = key.removeprefix("place.")
    value = json.loads(workspace.config["placeopt"].read_text())[field]
    workspace.parameters.data = {
        "workspace": {key: value},
        "step": {"step_params": {"placement": {key: value}}},
        "patch": {"config_overrides": {"placement.json": {field: value}}},
        "record": {"workspace_param_overrides": [{"key": key, "value": value}]},
    }[scope]
    with pytest.raises(ValueError, match="Remove") as exc:
        config.write_step_config(workspace, step)
    assert f"{classification} parameter '{key}'" in str(exc.value)
    assert not (step.directory / "config").exists()


@pytest.mark.parametrize("vt_key", ["timing_opt.vt_suffixes", "place.openroad_vt_suffixes"])
def test_step_config_precedence_and_input_propagation(workspace, step, make_step, vt_key):
    before = {
        p: p.read_bytes() for k, p in workspace.config.items() if k in {"placeopt", "optimization"}
    }
    workspace.config["routing"].write_text('{"RT":{"-bottom_routing_layer":"M1"}}')
    data = {
        "route.bottom_layer": "M2",
        "route.top_layer": "M6",
        vt_key: ["_HVT", "_LVT"],
        "timing_opt.hold_margin": 0.045,
        "place.target_density": 0.51,
        "step_params": {"placement": {"place.target_density": 0.68}},
    }
    workspace.parameters.data = deepcopy(data)
    path = config.write_step_config(workspace, step)
    assert path == step.directory / "config/placement.json"
    placement = json.loads(path.read_text())
    optimization = json.loads((step.directory / "config/optimization.json").read_text())
    expected = {
        "gpugr_bottom_routing_layer": "M2",
        "gpugr_top_routing_layer": "M6",
        "openroad_vt_suffixes": data[vt_key],
        "lef_input": [str(workspace.pdk.tech), str(workspace.pdk.lefs[0])],
        "base_design_name": "chip",
        "num_threads": 3,
        "target_density": 0.68,
        "def_input": str(step.input.def_),
        "verilog_input": str(step.input.verilog),
    }
    assert {key: placement[key] for key in expected} == expected
    assert optimization["vt_suffixes"] == data[vt_key]
    assert optimization["hold_stage"]["hold_margin"] == 0.045
    other = config.write_step_config(workspace, make_step("cts"))
    assert json.loads(other.read_text())["target_density"] == 0.51
    assert workspace.parameters.data == data
    assert {p: p.read_bytes() for p in before} == before


def test_config_and_consumption_receipts(step):
    analysis = step.directory / "analysis"
    payload = {"schema_version": 1, "backend": "cpu", "effective_params": {"gpu": 0}}
    effective = config.write_effective_config(step, payload)
    assert effective == analysis / "effective-config.json"
    assert json.loads(effective.read_text()) == {**payload, "step": "placement"}
    records = [{"param": "place.target_density", "value": 0.65, "cli_flag": "--set"}]
    receipt = config.write_parameter_consumption(
        step, attempt_id="try1", params_sha256="b" * 64, records=records, source_version="2.4"
    )
    assert receipt == analysis / "parameter-consumption.v1.json"
    assert json.loads(receipt.read_text()) == {
        "schema_version": 1,
        "step": "placement",
        "tool": "placeopt",
        "attempt_id": "try1",
        "params_sha256": "b" * 64,
        "source": "placeopt.effective_config",
        "source_version": "2.4",
        "records": records,
    }


@pytest.mark.parametrize("key", ["place.openroad_vt_suffixes", "timing_opt.vt_suffixes"])
def test_unconfigured_sg13g2_omits_vt_suffixes_and_validates_edits(workspace, step, key):
    # SG13G2 uses the unversioned default templates provided by the fixture.
    workspace.pdk.name = "sg13g2"
    assert "openroad_vt_suffixes" not in json.loads(
        config.write_step_config(workspace, step).read_text()
    )
    for invalid in ([], [""], ["_HVT", " "], [None], "_LVT"):
        workspace.parameters.data = {key: invalid}
        with pytest.raises(
            ValueError, match="openroad_vt_suffixes must contain at least one non-empty suffix"
        ):
            config.write_step_config(workspace, step)
    workspace.parameters.data = {key: ["_HVT", "_LVT"]}
    path = config.write_step_config(workspace, step)
    assert json.loads(path.read_text())["openroad_vt_suffixes"] == ["_HVT", "_LVT"]
