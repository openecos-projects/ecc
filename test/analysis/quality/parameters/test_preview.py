"""What-if batches must not start an edit, run a solver, or alter a generation."""

import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.parameters import analyze_parameters
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.workspace.paths import workspace_config_paths


def _fingerprint(root: Path):
    return {
        path.relative_to(root): (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).digest(),
        )
        for path in root.rglob("*")
        if path.is_file()
    }


def test_multiple_edits_use_project_flow_and_schema_without_writes(parameter_workspace):
    observed = []

    def resolve(base, data, pdk):
        observed.append((base, data["step_params"]["placement"], data["core"], pdk))
        return {}

    ws = parameter_workspace(placement_resolver=resolve)
    before = _fingerprint(ws.path)
    report = analyze_parameters(
        ws,
        [
            "timing_opt.hold_margin=0.07",
            "placement:place.target_density=0.59",
            "floorplan.core_util=0.42",
        ],
    )
    assert _fingerprint(ws.path) == before
    assert ws.unchanged()
    assert observed == [
        (
            {"target_density": 0.31},
            {"place.target_density": 0.59},
            {"utilitization": 0.42},
            "test_pdk",
        )
    ]
    expected_suffix = [step["name"] for step in ws.steps[1:]]
    assert report["preview"] == {
        "valid": True,
        "changes": [
            {
                "key": key,
                "before": old,
                "after": new,
                "firstAffected": first,
                "changed": True,
            }
            for key, old, new, first in (
                ("timing_opt.hold_margin", 0.09, 0.07, "placement"),
                ("placement:place.target_density", 0.52, 0.59, "placement"),
                ("floorplan.core_util", 0.48, 0.42, "pre_floorplan"),
            )
        ],
        "errors": [],
        "firstAffected": "pre_floorplan",
        "affected": expected_suffix,
        "invalidated": expected_suffix,
        "retained": ["synthesis"],
    }


def _lazy_workspace(create):
    ws = create(explicit={"geometry.mode": "lazy"})
    with (ws.path / "home/params.toml").open("a") as params:
        params.write('\n[params.geometry]\nmode = "lazy"\n')
    return ws


def test_preview_rejects_contradictory_geometry_aliases(parameter_workspace):
    ws = _lazy_workspace(parameter_workspace)
    result = analyze_parameters(ws, ["geometry.mode=lazy", "geometry.snapshot=true"])["preview"]
    assert not result["valid"]
    assert result["errors"] == [{"key": "geometry.snapshot", "code": "invalid_parameter_patch"}]
    assert result["changes"] == result["affected"] == result["invalidated"] == []


def test_geometry_alias_dirties_batch_with_unchanged_physical_edit(parameter_workspace):
    ws = _lazy_workspace(parameter_workspace)
    physical = "floorplan.core_util=0.48"
    result = analyze_parameters(ws, ["geometry.snapshot=true", physical])["preview"]
    assert result == analyze_parameters(ws, [physical, "geometry.mode=eager"])["preview"]
    assert result["changes"][-1] == {
        "key": "geometry.mode",
        "before": "lazy",
        "after": "eager",
        "firstAffected": None,
        "changed": True,
    }
    assert result["firstAffected"] == "pre_floorplan"
    assert result["affected"] == result["invalidated"] == [step["name"] for step in ws.steps[1:]]
    assert result["retained"] == ["synthesis"]


def test_dependency_read_changes_the_first_affected_step(parameter_workspace):
    ws = parameter_workspace()
    layer = analyze_parameters(ws, ["route.bottom_layer=M3"])["preview"]
    threads = analyze_parameters(ws, ["route.RT.-thread_number=4"])["preview"]
    assert (layer["firstAffected"], threads["firstAffected"]) == ("pre_floorplan", "routing")


@pytest.mark.parametrize("override", ["floorplan.core_util=0.48", "qor.profile=low_power"])
def test_no_op_and_output_preferences_preserve_physical_results(parameter_workspace, override):
    ws = parameter_workspace()
    preview = analyze_parameters(ws, [override])["preview"]
    assert preview["valid"]
    assert preview["firstAffected"] is None
    assert preview["affected"] == preview["invalidated"] == []
    assert preview["retained"] == [s["name"] for s in ws.steps]


def test_incomplete_flow_does_not_report_future_work_as_lost(parameter_workspace):
    ws = parameter_workspace()
    ws.steps[-1]["state"] = "Unstart"
    result = analyze_parameters(ws, ["floorplan.core_util=0.5"])
    preview = result["preview"]
    assert preview["affected"][-1] == "sta"
    assert "sta" not in preview["invalidated"] + preview["retained"]


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ("oops", "malformed_override"),
        ("no.such=3", "unknown_parameter"),
        ("place.target_density=0.66", "parameter_step_required"),
        ("sta:place.target_density=0.4", "parameter_not_applicable"),
        ("pre_floorplan:floorplan.core_util=0.6", "parameter_not_applicable"),
        ("cts:legalization.num_threads=4", "unsupported_native_parameter"),
        ("pdk.libs=[]", "parameter_requires_refresh"),
        ("synthesis.strategy=guess", "invalid_parameter"),
        ("floorplan.core_util=NaN", "invalid_parameter"),
        ("floorplan.core_util=1.01", "invalid_parameter"),
        ("floorplan.core_margin=[1]", "invalid_parameter"),
        ("placement:place.num_threads=true", "invalid_parameter"),
        ("placement:place.target_density=0.64", "unavailable_profile"),
        ("design.frequency_mhz=120", "invalid_frequency"),
        ("timing_opt.hold_margin=0.17", "conflicting_parameter_patch"),
        ('timing_opt.global_routing_rc={"x":1e500}', "invalid_parameter"),
        ("emir.technology_file_path=tech.dat", "invalid_scope"),
    ],
)
def test_invalid_batches_are_rejected_as_a_whole(parameter_workspace, override, code):
    ws = parameter_workspace()
    result = analyze_parameters(ws, ["timing_opt.hold_margin=0.12", override])["preview"]
    assert not result["valid"]
    assert [err["code"] for err in result["errors"]] == [code]
    assert result["changes"] == result["invalidated"] == result["affected"] == []


def test_pdk_choices_come_from_workspace_family(parameter_workspace):
    family = "sg13g2"
    ws = parameter_workspace(pdk=family)
    schema = lookup_schema("route.bottom_layer")
    assert schema is not None
    choices = schema.choices_for(family)
    assert choices
    valid = analyze_parameters(ws, [f"route.bottom_layer={choices[-1]}"])
    invalid = analyze_parameters(ws, ["route.bottom_layer=other"])
    assert valid["preview"]["valid"]
    assert invalid["preview"]["errors"] == [
        {"key": "route.bottom_layer", "code": "invalid_parameter"}
    ]


def test_invalid_combined_profile_never_leaks_internal_file_names(parameter_workspace):
    def invalid(base, params, pdk):
        raise ValueError("invalid combined profile /private/settings")

    ws = parameter_workspace(placement_resolver=invalid)
    result = analyze_parameters(ws, ["placement:place.target_density=0.61"])
    assert result["preview"]["errors"] == [{"key": "", "code": "invalid_placement"}]
    assert "/private" not in json.dumps(result)


def test_derived_configuration_drift_blocks_an_unsafe_preview(parameter_workspace):
    ws = parameter_workspace()
    path = workspace_config_paths(ws.path)["placeopt"]
    manifest = {"files": {path.name: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}}
    (ws.path / "home/config-derived-manifest.json").write_text(json.dumps(manifest))
    path.write_text(json.dumps({"target_density": 0.68}))
    result = analyze_parameters(ws, ["placement:place.target_density=0.71"])
    assert result["preview"]["errors"] == [
        {"key": "placement:place.target_density", "code": "conflicting_evidence"}
    ]
    assert any(issue["code"] == "modified_config" for issue in ws.issues)


@pytest.mark.parametrize(
    "override",
    [
        "cts.skew_bound=NaN",
        "cts.max_cap=inf",
        "cts.max_sink_tran=undefined",
        "floorplan.core_margin=[1,2,3]",
    ],
)
def test_typed_inputs_match_physical_quantity_and_config_arity(parameter_workspace, override):
    ws = parameter_workspace()
    preview = analyze_parameters(ws, [override])["preview"]
    assert not preview["valid"]
    assert preview["errors"][0]["code"] == "invalid_parameter"


@pytest.mark.parametrize("reverse", [False, True])
def test_shared_config_collision_is_reported_before_resolving_a_profile(
    parameter_workspace, reverse
):
    def unexpected_resolution(*_):
        pytest.fail("overlapping assignments should not reach profile validation")

    ws = parameter_workspace(placement_resolver=unexpected_resolution)
    edits = ["route.bottom_layer=M3", "placement:place.gpugr_bottom_routing_layer=M4"]
    if reverse:
        edits.reverse()
    result = analyze_parameters(ws, edits)["preview"]
    assert not result["valid"] and not result["changes"] and not result["affected"]
    assert result["errors"] == [
        {"key": edits[1].split("=")[0], "code": "conflicting_config_target"}
    ]


@pytest.mark.parametrize(
    "edits",
    [
        ["route.bottom_layer=M3", "placement:place.gpugr_bottom_routing_layer=M3"],
        ["placement:place.num_threads=6", "placeopt.dr_mode=fresh"],
    ],
)
def test_same_rendered_value_or_disjoint_step_targets_are_safe(parameter_workspace, edits):
    ws = parameter_workspace(placement_resolver=lambda *_: {})
    result = analyze_parameters(ws, edits)["preview"]
    assert result["valid"] and len(result["changes"]) == 2


def test_legalization_is_unsupported_and_not_recommended(parameter_workspace):
    key = "legalization.cell_padding_sites"
    result = analyze_parameters(parameter_workspace(), [f"{key}=3"])
    assert result["preview"]["errors"] == [{"key": key, "code": "unsupported_native_parameter"}]
    row = next(row for row in result["records"] if row["key"] == key)
    assert row["support"]["recommendable"] is False


def test_hold_preview_honors_placeopt_nonnegative_limit(parameter_workspace):
    from chipcompiler.data.config_params import placeopt_native

    ws = parameter_workspace()
    result = analyze_parameters(ws, ["timing_opt.hold_margin=-0.01"])
    preview = result["preview"]
    assert not preview["valid"]
    assert preview["errors"][0]["code"] == "invalid_parameter"
    assert not preview["affected"] and not preview["invalidated"]
    rows = {row["key"]: row["support"] for row in result["records"]}
    assert rows["timing_opt.hold_margin"]["native"] == "supported"
    assert rows["timing_opt.hold_margin"]["sourceVersion"] == placeopt_native.SOURCE_VERSION
    assert rows["timing_opt.hold_rc_mode"]["native"] == "unknown"
    assert rows["timing_opt.hold_rc_mode"]["sourceVersion"] is None
    assert rows["timing_opt.hold_margin"]["consumption"] == "unknown"
    assert analyze_parameters(parameter_workspace(name="zero"), ["timing_opt.hold_margin=0"])[
        "preview"
    ]["valid"]
