"""Run selectors, parallel execution receipts and authoritative failure evidence."""

import json

import pytest

from chipcompiler.analysis.diagnostics.failure import step_failure
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.analysis.quality.scope import scope
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.topology import build_flow_topology
from chipcompiler.data.step.failure_types import FailureKind
from chipcompiler.engine.step.arbitration import STOP_REASON_CODE
from chipcompiler.project.runtime_processes import normalize_run_id, write_run_result


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ({"only": "cts"}, ["cts"]),
        ({"from_step": "cts", "through_step": "cts"}, ["cts", "lec@cts"]),
        ({"from_step": "cts"}, ["cts", "lec@cts", "routing"]),
        ({"through_step": "cts"}, ["placement", "cts", "lec@cts"]),
    ],
)
def test_saved_selector_bounds_scope_without_events(chip_project, selection, expected):
    root, add = chip_project
    path = add(steps=("placement", "cts", "lec@cts", "routing"))
    ws = Project(root).workspace("base")
    run_id = normalize_run_id(None)
    ws.flow["run_id"] = ws.snapshot["flow"]["run_id"] = run_id
    entry = {"run_id": run_id, "runtime_id": "test", "started_at": 1, "selection": selection}
    write_run_result(path, "base", entry, "succeeded")
    plan, outcome = scope(ws)
    assert (outcome, plan["source"], plan["requestedSteps"]) == ("completed", "run", expected)
    assert plan["fullFlow"] == (expected[-1] == "routing")


def test_resume_keeps_inherited_prefix_and_skips_out_of_requested_set(chip_project):
    root, add = chip_project
    add(steps=("synthesis", "placement", "diff_opt", "cts", "lec@cts", "routing"))
    ws = Project(root).workspace("base")
    ws.steps[2]["state"] = "Skipped"
    ws.steps[-1]["state"] = "Unstart"
    ws.run_meta = {"through_step": "cts"}
    ws.started = {"intent": "rerun", "steps": ["placement", "cts", "lec@cts"]}
    plan, status = scope(ws)
    assert (status, plan["requestedSteps"], plan["skippedSteps"], plan["fullFlow"]) == (
        "completed",
        ["placement", "cts", "lec@cts"],
        ["diff_opt"],
        False,
    )


def test_reordered_peers_need_a_persisted_parallel_stage(chip_project):
    root, add = chip_project
    ledger = build_dynamic_flow_data({"start_step": "filler", "end_step": "drc", "skip_steps": []})
    steps = ledger.get("steps", [])
    names = [step["name"] for step in steps]
    add(steps=names)
    ws = Project(root).workspace("base")
    ws.flow["topology"] = build_flow_topology(steps)
    ws.started = {"steps": ["filler", "drc", "lvs"]}
    plan, execution = scope(ws)
    assert (execution, plan["requestedSteps"], plan["fullFlow"]) == ("completed", names, True)
    # Adding a dependency makes these two checks sequential.
    steps[-1]["input_step"] = "lvs"
    ws.flow["topology"] = build_flow_topology(steps)
    assert scope(ws)[1] == "unknown"


@pytest.mark.parametrize(
    ("steps", "meta"),
    [
        (["a", "c"], {}),
        (["c", "b", "a"], {}),
        (["a", "a"], {}),
        (["a", "../c"], {}),
        ([], {}),
        (["b"], {"only": "a"}),
        (["a", "b"], {"from_step": "a", "through_step": "c"}),
    ],
)
def test_bad_receipt_never_falls_back_to_wider_plan(chip_project, steps, meta):
    root, add = chip_project
    add(steps=("a", "b", "c"))
    ws = Project(root).workspace("base")
    ws.started = {"steps": steps}
    ws.run_meta = meta
    plan, execution = scope(ws)
    assert (execution, plan["source"], plan["requestedSteps"], plan["fullFlow"]) == (
        "unknown",
        "unknown",
        [],
        False,
    )
    assert ws.issues == [{"code": "plan_mismatch", "source": "run.started", "step": None}]


@pytest.mark.parametrize(
    "code", [*STOP_REASON_CODE.values(), "resource.oom_killed", "resource.job_timeout"]
)
def test_recognized_engine_failure_keeps_tool_kind_and_routes_diagnosis(chip_project, code):
    root, add = chip_project
    path = add()
    ledger = path / "home/flow.json"
    flow = json.loads(ledger.read_bytes())
    # Use ECC's real diagnostic producer. The tool kind alone is ambiguous.
    failure = step_failure(
        FailureKind.TOOL_CRASH,
        "worker stopped",
        log_file=None,
        workspace_dir=path,
        resource_observation={
            "raw_returncode": -9,
            "arbitration": {"primary_code": code, "confidence": "confirmed"},
        },
    )
    flow["steps"][0].update(state="Incomplete", failure=failure)
    ledger.write_text(json.dumps(flow))
    report = quality_report(root, Query("base"))
    assert report["scope"]["failureKind"] == failure["kind"]
    finding = report["findings"][0]
    expected = (
        ("resource_stopped", "resource_stop", "inspect_resource_limits")
        if code.startswith("resource.")
        else ("cancelled", "interrupted", "verify_scope")
    )
    assert (report["states"]["execution"], finding["code"], finding["action"]) == expected


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        (
            {"arbitration": {"primary_code": "resource.step_timeout", "confidence": "confirmed"}},
            "resource_stopped",
        ),
        (
            {"arbitration": {"primary_code": "resource.oom_killed", "confidence": "likely"}},
            "failed",
        ),
        (
            {
                "arbitration": {
                    "primary_code": "tool.abort",
                    "confidence": "confirmed",
                    "secondary_codes": ["resource.step_timeout"],
                }
            },
            "failed",
        ),
        ({"oom_kill_delta": 1}, "failed"),
        ({"oom_kill_delta": 1, "resource_domain_exclusive": True}, "resource_stopped"),
        ({"oom_kill_delta": 1, "victim_identity_verified": True, "attempt_id": "old"}, "failed"),
    ],
)
def test_kill_requires_confirmed_same_attempt_evidence(chip_project, observation, expected):
    root, add = chip_project
    add(steps=("dependent", "worker"))
    ws = Project(root).workspace("base")
    blocked, worker = ws.steps
    blocked.update(state="Unstart", failure={"kind": "gate_blocked"})
    worker.pop("active_generation_id")
    worker.update(state="Incomplete", failure={"kind": "tool_crash", "code": "step.killed"})
    worker["resource_observation"].update(observation)
    plan, outcome = scope(ws)
    assert (outcome, plan["failedStep"], plan["blockedSteps"]) == (
        expected,
        "worker",
        ["dependent"],
    )


def test_successful_terminal_selector_requires_a_completed_prefix_for_delivery(chip_project):
    root, add = chip_project
    add(steps=("synthesis", "cts"))
    ws = Project(root).workspace("base")
    ws.run_meta = {"only": "cts", "state": "succeeded"}
    assert scope(ws)[0]["fullFlow"]
    ws.steps[0]["state"] = "Incomplete"
    plan, execution = scope(ws)
    assert (execution, plan["fullFlow"]) == ("completed", False)


@pytest.mark.parametrize(
    ("state", "expected"), [("interrupted", "cancelled"), ("failed", "failed")]
)
def test_run_receipt_resolves_an_unexplained_incomplete_step(chip_project, state, expected):
    root, add = chip_project
    add()
    ws = Project(root).workspace("base")
    ws.steps[0]["state"] = "Incomplete"
    ws.run_meta = {"state": state}
    assert scope(ws)[1] == expected
