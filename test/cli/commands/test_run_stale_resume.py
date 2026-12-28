"""Resume must not silently reuse an STA response built from a superseded RCX run."""

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.cli.core.inputs import OutputOptions, ProjectOptions, RunInput
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.cli.project.config import ProjectConfig
from chipcompiler.cli.project.run_existing import run_existing_workspace
from chipcompiler.cli.project.run_process import RunOutcome
from chipcompiler.cli.project.run_workspace import execute_workspace_run
from chipcompiler.data import load_workspace
from chipcompiler.data.handshake import load_response, write_response
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.config import load_workspace_config, save_workspace_config
from chipcompiler.engine import EngineFlow, reconcile
from chipcompiler.engine.rerun import StepRunResult
from test.cli.commands.test_flow_continuation import RTL2GDS_NAMES, _write_existing_workspace
from test.flow_fixture import publish_response


@pytest.fixture
def stale_workspace(tmp_path, minimal_ics55_pdk_factory) -> Path:
    root = tmp_path / "chip"
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    _write_existing_workspace(root, RTL2GDS_NAMES, pdk_root=pdk)
    # Persist the normal flow options before breaking the link: a ledger save resets stale steps.
    load_workspace(root)
    link = publish_response(root, "rcx_ecc")
    publish_response(root, "sta_ecc")
    sta = root / "sta_ecc"
    response = load_response(sta)
    assert response is not None
    write_response(sta, replace(response, upstream={AnalysisData.PARASITICS: link}))
    (root / "rcx_ecc/rsp.json").unlink()
    return root


def _reset(root: Path, name: str):
    ledger = root / "home/flow.json"
    data = json.loads(ledger.read_text())
    next(s for s in data["steps"] if s["name"] == name)["state"] = "Unstart"
    ledger.write_text(json.dumps(data))


def _run(root: Path, entry: str, *, registered=False, **selectors):
    project = str(root.parent)
    ctx = CommandContext(project, project, str(root), root.name, OutputMode.PLAIN)
    command = RunInput(OutputOptions(), ProjectOptions(project), **selectors)
    if entry == "workspace":
        return execute_workspace_run(
            command, str(root), root.name, project_dir=project if registered else None, ctx=ctx
        )
    return run_existing_workspace(
        command, ctx, ProjectConfig(), str(root), root.name, {}, [], workspace_registered=registered
    )


@pytest.mark.parametrize("entry", ["workspace", "existing"])
@pytest.mark.parametrize("unfinished_tail", [False, True], ids=["no_op", "resume"])
def test_resume_rejects_skipped_stale_success(stale_workspace, monkeypatch, entry, unfinished_tail):
    root = stale_workspace
    if unfinished_tail:
        _reset(root, "harden")
    outcome = RunOutcome()
    monkeypatch.setattr(
        "chipcompiler.cli.project.run_process.managed_run_process",
        lambda *args, **kwargs: nullcontext(outcome),
    )
    warning = {"kind": "warning", "warning": "spec_drift"}
    monkeypatch.setattr(
        "chipcompiler.cli.project.spec_drift.workspace_spec_drift_warning", lambda _: warning
    )
    result = _run(root, entry, registered=True, resume=True)
    assert result.exit_code == 1
    assert outcome.error is not None
    assert result.records == (
        warning,
        {
            "kind": "error",
            "error": "flow_stale",
            "workspace_id": root.name,
            "workspace": str(root),
            "reason": outcome.error["message"],
            "stale_steps": ["sta"],
            "earliest_step": "rcx",
            "rerun_cmd": "ecc run --from rcx",
        },
    )
    assert outcome.error["code"] == "flow_stale"


@pytest.fixture
def selected_steps(monkeypatch):
    selected: list[str] = []

    def preflight(flow, steps, **kwargs):
        selected.extend(steps)
        return {}

    monkeypatch.setattr("chipcompiler.cli.project.run_preflight.build_run_preflight", preflight)
    monkeypatch.setattr(EngineFlow, "create_step_workspaces", lambda self, **kwargs: None)
    monkeypatch.setattr(
        "chipcompiler.cli.rendering.progress.run_with_step_progress",
        lambda *args, **kwargs: StepRunResult(ok=True, executed=tuple(selected)),
    )
    return selected


@pytest.mark.parametrize("entry", ["workspace", "existing"])
@pytest.mark.parametrize("reset", ["sta", "rcx"])
def test_resume_allows_reconciled_rerun_suffix(
    stale_workspace, monkeypatch, entry, reset, selected_steps
):
    reconcile_locked = reconcile.reconcile_workspace_locked

    def reset_during_reconcile(*args, **kwargs):
        _reset(stale_workspace, reset)
        return reconcile_locked(*args, **kwargs)

    monkeypatch.setattr(reconcile, "reconcile_workspace_locked", reset_during_reconcile)
    result = _run(stale_workspace, entry, resume=True)
    assert result.exit_code == 0
    assert selected_steps == RTL2GDS_NAMES[RTL2GDS_NAMES.index(reset) :]


@pytest.mark.parametrize("selector", [{"from_step": "rcx"}, {"only": "sta", "force": True}])
def test_explicit_recovery_bypasses_guard(stale_workspace, selected_steps, selector):
    result = _run(stale_workspace, "workspace", **selector)
    assert result.exit_code == 0
    assert "sta" in selected_steps


@pytest.mark.parametrize("entry", ["workspace", "existing"])
def test_resume_ignores_stale_success_beyond_target(stale_workspace, entry):
    params = load_workspace_config(stale_workspace)
    params.pop("_flow")
    assert save_workspace_config(stale_workspace, params, {"start": "synthesis", "end": "rcx"})
    result = _run(stale_workspace, entry, resume=True)
    assert result.exit_code == 0 and result.records[0]["no_op"]


def test_resume_ignores_stale_success_beyond_to(stale_workspace):
    result = _run(stale_workspace, "workspace", resume=True, to_step="rcx")
    assert result.exit_code == 0 and result.records[0]["no_op"]


def test_resume_to_step_still_blocks_stale_inserted_check(tmp_path, minimal_ics55_pdk_factory):
    root = tmp_path / "chip"
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    _write_existing_workspace(root, RTL2GDS_NAMES, pdk_root=pdk)
    load_workspace(root)
    params = load_workspace_config(root)
    flow_cfg = params.pop("_flow")
    flow_cfg["insert_steps"] = ["lec@cts"]
    assert save_workspace_config(root, params, flow_cfg)

    ledger_path = root / "home/flow.json"
    data = json.loads(ledger_path.read_text())
    cts_idx = next(i for i, step in enumerate(data["steps"]) if step["name"] == "cts")
    data["steps"].insert(
        cts_idx + 1,
        {
            "name": "lec@cts",
            "tool": "kepler_formal",
            "category": "CHECKER",
            "state": "Success",
            "directory": "lec@cts_kepler_formal",
        },
    )
    ledger_path.write_text(json.dumps(data))

    cts_directory = data["steps"][cts_idx]["directory"]
    cts_link = publish_response(root, cts_directory)
    (root / "lec@cts_kepler_formal").mkdir(parents=True, exist_ok=True)
    publish_response(root, "lec@cts_kepler_formal")
    lec_rsp = load_response(root / "lec@cts_kepler_formal")
    assert lec_rsp is not None
    write_response(root / "lec@cts_kepler_formal", replace(lec_rsp, design_source=cts_link))
    (root / cts_directory / "rsp.json").unlink()

    result = _run(root, "workspace", resume=True, to_step="cts")
    assert result.exit_code == 1
    assert result.records[0]["error"] == "flow_stale"
    assert result.records[0]["stale_steps"] == ["lec@cts"]
