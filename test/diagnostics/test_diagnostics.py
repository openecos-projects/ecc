import io
import json

import pytest

from chipcompiler.cli.core.records import enrich_error_record, error_record
from chipcompiler.cli.inspection.failure import failure_fields
from chipcompiler.cli.rendering.pretty import render_error
from chipcompiler.data.step.failure import FailureKind, checklist_gate_failure, step_failure
from chipcompiler.diagnostics.model import StructuredStepError, diagnostic_fingerprint, make_action
from chipcompiler.engine.resource_observation import classify_kill_oom


def test_catalog_enrichment_is_optional_and_preserves_caller_guidance():
    raw = error_record("step_output_not_published", step="one two")
    assert enrich_error_record(raw)["next_cmd"] == "ecc log 'one two'"
    assert enrich_error_record(error_record("step_output_not_published"))["next_cmd"] == "ecc log"
    assert enrich_error_record({"error": "other"}) == {"error": "other"}
    caller = {**raw, "hint": "Inspect this run", "next_cmd": "ecc status"}
    assert enrich_error_record(caller) == caller
    out = io.StringIO()
    render_error([raw], file=out, color=False)
    assert "Inspect the producing step" in out.getvalue()
    assert "next_cmd" not in raw


def test_structured_origin_overrides_log_and_telemetry(tmp_path):
    log = tmp_path / "step.log"
    log.write_text("ERROR: Cannot allocate memory\n")
    action = make_action("open_source", "Open source", params={}, prefer_fork=False)
    assert "params" not in action and action.get("prefer_fork") is False
    origin = StructuredStepError(
        "source.invalid", "Bad source", substage="read", facts={"line": 2}, actions=[action]
    )
    data = json.loads(json.dumps(origin.to_dict()))
    assert StructuredStepError.from_dict(data) == origin
    assert diagnostic_fingerprint(data) == diagnostic_fingerprint(dict(reversed(data.items())))
    message = "worker reported failure."
    failure = step_failure(
        FailureKind.TOOL_ERROR,
        message,
        log_file=log,
        workspace_dir=tmp_path,
        structured_error=data,
        resource_observation={"oom_kill_delta": 1},
    )
    assert failure == {
        "kind": "input_error",
        "summary": "Bad source",
        "message": message,
        "substage": "read",
        "code": "source.invalid",
        "confidence": "confirmed",
        "facts": {"line": 2},
        "actions": [action],
        "log": "step.log",
        "evidence": [{"line": 1, "level": "error", "text": "ERROR: Cannot allocate memory"}],
    }


@pytest.mark.parametrize(
    ("facts", "code", "confidence"),
    [
        (
            {"oom_kill_delta": 2, "resource_domain_exclusive": True, "evidence_complete": True},
            "resource.oom_killed",
            "confirmed",
        ),
        (
            {"oom_kill_delta": 1, "victim_identity_verified": True, "evidence_complete": True},
            "resource.oom_killed",
            "confirmed",
        ),
        # Missing evidence_complete must NOT be treated as complete (P1-12)!
        (
            {"oom_kill_delta": 1, "resource_domain_exclusive": True},
            "step.killed",
            "unknown",
        ),
        # Shared cgroup (resource_domain_exclusive=False, victim unverified) must NOT false-confirm
        # OOM!
        (
            {
                "oom_kill_delta": 1,
                "process_tree_isolated": True,
                "resource_domain_exclusive": False,
                "victim_identity_verified": False,
            },
            "step.killed",
            "unknown",
        ),
        (
            {"oom_kill_delta": 1, "resource_domain_exclusive": True, "evidence_complete": False},
            "step.killed",
            "unknown",
        ),
        ({"peak_rss_mb": 9000, "mem_available_mb_at_exit": 400}, "step.killed", "likely"),
        ({"peak_rss_mb": 512, "mem_available_mb_at_exit": 250}, "step.killed", "likely"),
        ({"peak_rss_mb": 50, "mem_available_mb_at_exit": 200}, "step.killed", "unknown"),
        ({"oom_event_delta": 1}, "step.killed", "unknown"),
        ({}, "step.killed", "unknown"),
    ],
)
def test_sigkill_diagnosis(tmp_path, facts, code, confidence):
    assert classify_kill_oom(facts) == (code, confidence, facts)
    log = tmp_path / "step.log"
    log.write_text("design.v:1: ERROR: bad port\n")
    obs = {**facts, "raw_returncode": -9}
    failure = step_failure(
        FailureKind.TOOL_CRASH,
        "worker exited with code -9.",
        log_file=log,
        workspace_dir=tmp_path,
        resource_observation=obs,
    )
    assert (failure.get("code"), failure.get("confidence")) == (code, confidence)
    for k, v in facts.items():
        assert failure.get("facts", {}).get(k) == v
    assert [action["id"] for action in failure.get("actions", [])] == [
        "reduce_parallelism",
        "resume",
    ]


def test_macro_gate_uses_step_checklist_and_projects_recovery(tmp_path):
    checklist = tmp_path / "checklist.json"
    checklist.write_text(
        json.dumps(
            {
                "checklist": [
                    {"id": "manual.macro.placement.partial", "blocked": True, "unplaced": ["ram"]},
                ]
            }
        )
    )
    failure = checklist_gate_failure(
        {
            "name": "macro_placement",
            "checklist_status": {"source": checklist.name, "status": "blocked"},
        },
        blocked_step="post_floorplan",
        downstream_steps=["post_floorplan", "placement"],
        workspace_dir=tmp_path,
    )
    assert failure["summary"] == "waiting for manual macro placement before post_floorplan can run"
    assert (failure.get("code"), failure.get("facts", {}).get("unplaced")) == (
        "macro.manual_placement_required",
        ["ram"],
    )
    assert failure.get("actions") == [
        make_action(
            "open_macro_editor",
            "Place macros in Chip Viewer",
            ui_target="chip_viewer.macro_placement",
            cli_command="ecc chipview --step macro_placement",
            rerun_from_step="macro_placement",
        )
    ]
    assert failure.get("blocked_steps") == ["post_floorplan"]
    assert failure.get("affected_steps") == ["post_floorplan", "placement"]
    fields = failure_fields({"failure": failure}, json_output=True)
    assert (fields["cause_step"], fields["recovery_start_step"], fields["confidence"]) == (
        "macro_placement",
        "macro_placement",
        "confirmed",
    )
    out = io.StringIO()
    render_error([{"error": "workspace_failed", "failure": failure}], file=out, color=False)
    assert "Place macros in Chip Viewer" in out.getvalue()


def test_explicit_terminal_memory_error_precedes_kill_telemetry(tmp_path):
    log = tmp_path / "step.log"
    log.write_text("loading data\nMemoryError\n")
    failure = step_failure(
        FailureKind.TOOL_CRASH,
        "worker exited with code -9.",
        log_file=log,
        workspace_dir=tmp_path,
        resource_observation={"oom_kill_delta": 1},
    )
    assert (failure.get("code"), failure.get("confidence"), failure.get("facts")) == (
        "tool.unclassified_failure",
        "likely",
        {"memory_error": "MemoryError", "allocation_failure": True},
    )


def test_catalog_preserves_workspace_and_project_context():
    record = error_record("workspace_busy", project="/p dir", workspace="foo;bar")
    assert (
        enrich_error_record(record)["next_cmd"]
        == "ecc status --project '/p dir' --workspace 'foo;bar'"
    )


def test_diagnostic_producer_defaults_to_installed_ecc_version():
    from chipcompiler.diagnostics.core.model import build_diagnostic_record
    from chipcompiler.utility.version import ecc_version

    record = build_diagnostic_record(code="source.invalid", summary="Bad source")
    assert record["producer"]["tool_version"] == ecc_version()
    explicit = build_diagnostic_record(
        code="source.invalid", summary="Bad source", tool_version="2"
    )
    assert explicit["producer"]["tool_version"] == "2"
