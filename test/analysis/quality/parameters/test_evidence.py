"""Resolution, generated configuration and actual tool adoption stay separate."""

import json
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.parameters import (
    analyze_parameters,
    parameter_snapshot,
    resolved_parameters,
)
from chipcompiler.data.parameter_schema import lookup_schema


def _row(report: dict, key: str) -> dict:
    return next(row for row in report["records"] if row["key"] == key)


def _edit(path: Path, update) -> None:
    document = json.loads(path.read_text())
    update(document)
    path.write_text(json.dumps(document))


def test_edit_journal_does_not_rewrite_creation_or_project(parameter_workspace):
    ws = parameter_workspace()
    result = analyze_parameters(ws)
    schema = lookup_schema("floorplan.core_util")
    assert schema is not None and schema.range is not None
    assert _row(result, schema.param) == {
        "key": schema.param,
        "step": None,
        "type": schema.type,
        "range": list(schema.range),
        "unit": schema.unit or "",
        "outputOnly": False,
        "firstAffected": "pre_floorplan",
        "support": {
            "schemaVersion": 1,
            "catalogued": True,
            "native": "unknown",
            "basis": "unknown",
            "sourceVersion": None,
            "consumption": "unknown",
            "improved": None,
            "recommendable": True,
        },
        "status": "overridden",
        "recordedAt": ["pre_floorplan"],
        "source": "workspace",
        "default": schema.default_for("test_pdk"),
        "project": 0.55,
        "creation": 0.63,
        "current": 0.48,
        "resolved": 0.48,
        "config": 0.48,
    }
    assert result["complete"] and not result["reasons"]
    assert _row(result, "timing_opt.hold_margin")["unit"] == "ns"
    assert _row(result, "floorplan.core_margin")["unit"] == "um"


def test_explicit_zero_and_generated_override_have_different_meaning(parameter_workspace):
    key = "timing_opt.hold_margin"
    ws = parameter_workspace(explicit={key: 0})
    for name in ("cts", "routing"):
        path = ws.path / f"custom_{name}/params.json"
        _edit(
            path, lambda doc: doc["config"]["optimization"].update({"hold_stage.hold_margin": 0.06})
        )
    result = analyze_parameters(ws)
    row = _row(result, key)
    assert (row["status"], row["resolved"], row["config"]) == ("adjusted", 0, 0.06)
    assert parameter_snapshot(ws).values[key] == 0.06


def test_duplicate_projection_and_output_only_edits_are_not_physical_knobs(parameter_workspace):
    ws = parameter_workspace()
    values = resolved_parameters(ws)
    assert values["placement:place.target_density"] == 0.52
    assert set(values).isdisjoint({"qor.profile", "qor.power_budget_w", "place.target_density"})
    assert len([key for key in values if key.endswith("run_analysis")]) == 1


def test_conflicting_step_values_are_not_usable_for_attribution(parameter_workspace):
    ws = parameter_workspace()
    key = "flow.run_analysis"

    def invert(doc):
        entry = next(row for row in doc["parameters"] if row["param"] == key)
        entry["value"] = not entry["value"]

    _edit(ws.path / "custom_routing/params.json", invert)
    report = analyze_parameters(ws, [key + "=false"])
    assert not report["complete"]
    assert "divergent_steps" in report["reasons"]
    assert _row(report, key)["status"] == "conflict"
    assert key not in parameter_snapshot(ws).values
    assert report["preview"]["errors"] == [{"key": key, "code": "conflicting_evidence"}]


@pytest.mark.parametrize(
    ("artifact", "change", "reason"),
    [
        ("req.json", {"attempt_id": "expired-run"}, "generation_mismatch"),
        ("params.json", {"tool": "unrelated"}, "mismatched_record"),
        ("state.json", {"active_generation_id": "new-run"}, "generation_mismatch"),
    ],
)
def test_an_old_attempt_cannot_be_mixed_with_a_new_generation(
    parameter_workspace, artifact, change, reason
):
    ws = parameter_workspace()
    for name in ("cts", "routing"):
        _edit(ws.path / f"custom_{name}" / artifact, lambda doc: doc.update(change))
    snapshot = parameter_snapshot(ws)
    assert not snapshot.complete and reason in snapshot.reasons
    assert "timing_opt.hold_margin" not in snapshot.values
    row = _row(analyze_parameters(ws), "timing_opt.hold_margin")
    assert row["status"] == "unknown" and "resolved" not in row


def test_missing_or_malformed_step_evidence_keeps_the_remaining_steps(parameter_workspace):
    ws = parameter_workspace()
    (ws.path / "custom_placement/params.json").write_bytes(b"{broken")
    snapshot = parameter_snapshot(ws)
    assert not snapshot.complete
    assert snapshot.reasons == ["missing_record"]
    assert "placement:place.target_density" not in snapshot.values
    assert snapshot.values["timing_opt.hold_margin"] == 0.09


def test_failed_or_pending_step_records_are_not_reused(parameter_workspace):
    ws = parameter_workspace()
    ws.steps[-1]["state"] = "Incomplete"
    run = parameter_snapshot(ws)
    assert not run.complete and "incomplete_step" in run.reasons
    assert "sta.max_paths" not in run.values
    assert _row(analyze_parameters(ws), "sta.max_paths")["status"] == "unknown"


def test_changed_input_is_retained_in_evidence_without_polluting_history(parameter_workspace):
    ws = parameter_workspace()
    toml = ws.path / "home/params.toml"
    toml.write_text(toml.read_text().replace("utilitization = 0.48", "utilitization = 0.42"))
    key = "floorplan.core_util"
    row = _row(analyze_parameters(ws), key)
    assert row["status"] == "drift"
    assert (row["current"], row["creation"], row["resolved"]) == (0.42, 0.63, 0.48)
    assert set(row["drift"]) == {"journal_mismatch", "resolved_changed", "snapshot_changed"}
    assert parameter_snapshot(ws).values[key] == 0.48


def test_cloned_configurations_match_by_content_and_never_reveal_paths(
    parameter_workspace, tmp_path
):
    def make(root: str, contents: str):
        path = tmp_path / root / "config/technology.data"
        path.parent.mkdir(parents=True)
        path.write_text(contents)
        return parameter_workspace(
            root,
            explicit={
                "emir.technology_file_path": str(path),
                "sta.liberty": [{"path": [str(path)]}],
                "db.vcd_path": "/private/token/SECRET",
            },
            extra_steps={"emir": "ecc"},
        )

    first = make("different_prefix", "versionA")
    replica = make("another_prefix", "versionA")
    newer = make("third_prefix", "versionB")
    before, after, changed = [parameter_snapshot(ws) for ws in (first, replica, newer)]
    assert before.complete and after.complete and changed.complete
    assert before == after
    assert {key for key in after.values if after.values[key] != changed.values[key]} == {
        "emir.technology_file_path",
        "sta.liberty",
    }
    combined = json.dumps([analyze_parameters(first), before.values])
    assert all(secret not in combined for secret in ("SECRET", "technology.data", str(tmp_path)))


def test_unknown_workspace_version_prevents_preview_but_keeps_observations(parameter_workspace):
    ws = parameter_workspace()
    (ws.path / "home/params.toml").write_text("schema_version = 999999\n")
    result = analyze_parameters(ws, ["floorplan.core_util=0.45"])
    assert result["preview"]["errors"] == [{"key": "", "code": "missing_parameters"}]
    assert _row(result, "floorplan.core_util")["resolved"] == 0.48


def test_step_symlink_is_not_followed(parameter_workspace, tmp_path):
    ws = parameter_workspace()
    path = ws.path / "custom_placement/params.json"
    unrelated = tmp_path / "private.json"
    path.rename(unrelated)
    path.symlink_to(unrelated)
    result = parameter_snapshot(ws)
    assert "missing_record" in result.reasons and not result.complete
    assert "placement:place.target_density" not in result.values


def test_implicit_core_margin_read_from_template_without_snapshot(parameter_workspace):
    from chipcompiler.data.workspace.paths import workspace_config_paths

    ws = parameter_workspace(explicit={"floorplan.core_margin": [4, 5]})
    (ws.path / "home/engineering-snapshot.json").unlink()
    path = workspace_config_paths(ws.path)["floorplan"]
    margin = {"left_micron": 4, "right_micron": 4, "top_micron": 5, "bottom_micron": 5}
    path.write_text(json.dumps({"die_builder": {"margin": margin}}))
    report = analyze_parameters(ws, ["floorplan.core_margin=[6,7]"])
    assert _row(report, "floorplan.core_margin")["current"] == [4, 5]
    assert report["preview"]["valid"]


def test_conflicting_template_values_block_preview(parameter_workspace):
    from chipcompiler.data.workspace.paths import workspace_config_paths

    ws = parameter_workspace()
    path = workspace_config_paths(ws.path)["floorplan"]
    margin = {"left_micron": 3, "right_micron": 4, "top_micron": 5, "bottom_micron": 5}
    path.write_text(json.dumps({"die_builder": {"margin": margin}}))
    report = analyze_parameters(ws, ["floorplan.core_margin=[6,7]"])
    assert "divergent_config" in _row(report, "floorplan.core_margin")["drift"]
    assert report["preview"]["errors"][0]["code"] == "conflicting_evidence"
