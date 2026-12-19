"""Hardening tests for handshake verification, ledger rollback/pointers, and resume selectors."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import OriginDesign, StateEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument, FlowStepEntry
from chipcompiler.data.flow.ledger import (
    clear_flow_states,
    commit_step_generation_pointer,
    invalidate_step_and_suffix,
    reset_step_record,
    save_ledger,
    set_flow_state,
)
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepResponse,
    load_verified_response,
    write_response,
)
from chipcompiler.data.handshake.request import _link
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.step.generation_verify import HEAD_NAME, read_verified_artifact_bytes
from chipcompiler.data.step.results import apply_step_results, persist_step_results, results_digest
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.reconcile import classify_workspace, reconcile_workspace
from chipcompiler.engine.rerun import _built_on, run_only, run_resume, selected_step_names
from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    invalidate_engineering_snapshot,
)
from chipcompiler.engine.storage.generations import GenerationStore, evaluate_resume_eligibility


def _make_response(step: str, attempt_id: str, *, status: ResponseStatus = ResponseStatus.SUCCESS):
    return StepResponse(
        step=step,
        tool="ecc",
        attempt_id=attempt_id,
        status=status,
        design=DesignFiles(),
        design_states=frozenset(),
        outputs={},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )


def test_f03_single_fd_response_verification_and_link_pointer_binding(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    write_response(step_dir, _make_response("synthesis", "att_1"))

    # Missing Head -> strict committed mode fails closed even with matching mirror
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_1",
            expected_step="synthesis",
            require_committed=True,
        )
        is None
    )

    # Committed generation WITHOUT rsp.json entry -> rejected in BOTH strict & non-strict modes!
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("att_1")
    (stg / "net.v").write_text("module m; endmodule\n", encoding="utf-8")
    res_no_rsp = store.commit_generation("att_1")
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_1",
            expected_manifest_sha256=res_no_rsp.head.manifest_sha256,
            expected_step="synthesis",
            require_committed=True,
        )
        is None
    )
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_1",
            expected_step="synthesis",
            require_committed=False,
        )
        is None
    )
    unlinked = _link(
        tmp_path,
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "att_1",
            "manifest_sha256": res_no_rsp.head.manifest_sha256,
        },
    )
    assert unlinked.attempt_id is None

    # Commit G1 then G2; _link() pointing to G1 MUST NOT accept G2! (R10-03)
    stg1 = store.prepare_staging("att_g1")
    write_response(stg1, _make_response("synthesis", "att_g1"))
    c1 = store.commit_generation("att_g1")
    stg2 = store.prepare_staging("att_g2")
    write_response(stg2, _make_response("synthesis", "att_g2"))
    c2 = store.commit_generation("att_g2", previous_active_generation_id="att_g1")

    stale_link = _link(
        tmp_path,
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "att_g1",
            "manifest_sha256": c1.head.manifest_sha256,
        },
    )
    assert stale_link.attempt_id is None

    # Incomplete pointer in ledger record rejected by _link()
    half_link = _link(
        tmp_path,
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "att_g2",
        },
    )
    assert half_link.attempt_id is None

    # Valid pointer + corrupted UTF-8 mirror recovers via single-FD verified bytes
    (step_dir / "rsp.json").write_bytes(b"\xff\xfe\xfd")
    ok_link = _link(
        tmp_path,
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "att_g2",
            "manifest_sha256": c2.head.manifest_sha256,
        },
    )
    assert ok_link.attempt_id == "att_g2"

    # Direct single-FD verifier returns exact verified bytes matching manifest entry
    gen_dir = store.generations_root / "att_g2"
    rsp_entry = next(f for f in c2.manifest.files if f.relative_path == "rsp.json")
    verified_path, verified_bytes = read_verified_artifact_bytes(gen_dir, "att_g2", rsp_entry)
    assert verified_path == gen_dir / "rsp.json"
    assert json.loads(verified_bytes.decode("utf-8"))["attempt_id"] == "att_g2"


def test_f04_and_f05_ledger_memory_rollback_paired_pointers_and_snapshot_reset(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "home").mkdir(parents=True)
    step1_dir = ws / "01_synthesis_ecc"
    step2_dir = ws / "02_pre_floorplan_ecc"
    step1_dir.mkdir()
    step2_dir.mkdir()

    # R10-05 #3: Existing step dir with NO .generations rejects fabricated pointer commit!
    flow = SimpleNamespace(
        path=ws / "home" / "flow.json",
        read_only=False,
        data={
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "ecc",
                    "directory": "01_synthesis_ecc",
                    "state": StateEnum.Ongoing.value,
                    "runtime": "0:0:1",
                    "peak memory (mb)": 10,
                },
                {
                    "name": "pre_floorplan",
                    "tool": "ecc",
                    "directory": "02_pre_floorplan_ecc",
                    "state": StateEnum.Unstart.value,
                    "runtime": "",
                    "peak memory (mb)": 0,
                },
            ]
        },
    )
    assert commit_step_generation_pointer(flow, "synthesis", "fake_gen", "a" * 64) is False

    # Commit generation A then B on step 1
    store1 = GenerationStore(step1_dir, "synthesis")
    stg_a = store1.prepare_staging("gen_A")
    (stg_a / "a.v").write_text("a", encoding="utf-8")
    commit_a = store1.commit_generation("gen_A")
    stg_b = store1.prepare_staging("gen_B")
    (stg_b / "a.v").write_text("b", encoding="utf-8")
    commit_b = store1.commit_generation("gen_B", previous_active_generation_id="gen_A")

    # Reject stale gen_A after Head moved to gen_B
    assert (
        commit_step_generation_pointer(flow, "synthesis", "gen_A", commit_a.head.manifest_sha256)
        is False
    )

    # R10-05 #2: Save Success record without pointer while valid Head exists -> BOTH flow.json,
    # state.json, and results_digest carry the synchronized valid pointer!
    flow.data["steps"][0]["state"] = StateEnum.Success.value
    assert save_ledger(flow) is True
    flow_doc = json.loads((ws / "home" / "flow.json").read_text(encoding="utf-8"))
    state_doc = json.loads((step1_dir / "state.json").read_text(encoding="utf-8"))
    assert flow_doc["steps"][0]["active_generation_id"] == "gen_B"
    assert flow_doc["steps"][0]["manifest_sha256"] == commit_b.head.manifest_sha256
    assert state_doc["active_generation_id"] == "gen_B"
    assert state_doc["manifest_sha256"] == commit_b.head.manifest_sha256
    assert flow_doc["step_results_digest"] == results_digest(flow_doc["steps"])

    # R10-05 #1 / R11-13: Removing manifest_sha256 from state.json -> reload genuinely loads
    # state.json (digest matches reloaded ledger!) and rejects the incomplete pointer record!
    del state_doc["manifest_sha256"]
    state_doc["runtime"] = "0:9:99"
    (step1_dir / "state.json").write_text(json.dumps(state_doc), encoding="utf-8")
    reloaded = json.loads((ws / "home" / "flow.json").read_text(encoding="utf-8"))
    del reloaded["steps"][0]["active_generation_id"]
    del reloaded["steps"][0]["manifest_sha256"]
    reloaded["step_results_digest"] = results_digest(reloaded["steps"])
    apply_step_results(reloaded, ws, digest_field="step_results_digest")
    assert "active_generation_id" not in reloaded["steps"][0]
    assert "manifest_sha256" not in reloaded["steps"][0]
    assert reloaded["steps"][0]["runtime"] != "0:9:99"

    # R10-05 #4: Snapshot invalidation clears BOTH active_generation_id AND manifest_sha256!
    snap_ws = Workspace(directory=ws, design=OriginDesign(name="gcd", top_module="gcd"))
    snap_ws.flow.data = cast("FlowDocument", json.loads(json.dumps(flow_doc)))
    created_snap = create_engineering_snapshot(snap_ws, cause="test.init")
    inv_snap = invalidate_engineering_snapshot(
        snap_ws,
        workspace_id=created_snap["workspaceId"],
        cause="test.invalidate",
        first_invalidated_step="synthesis",
    )
    snap_step = inv_snap["flow"]["steps"][0]
    assert snap_step["state"] == StateEnum.Unstart.value
    assert "active_generation_id" not in snap_step
    assert "manifest_sha256" not in snap_step

    # R10-04: Corrupt step 2's Head; set_flow_state(), clear_flow_states(), and
    # invalidate_step_and_suffix() MUST restore BOTH disk AND in-memory state on WorkspaceError!
    flow.data["steps"][0]["state"] = StateEnum.Ongoing.value
    assert save_ledger(flow) is True
    before_state1 = (step1_dir / "state.json").read_text(encoding="utf-8")
    before_flow = (ws / "home" / "flow.json").read_text(encoding="utf-8")
    (step2_dir / ".generations").mkdir(parents=True)
    (step2_dir / ".generations" / HEAD_NAME).write_text("{corrupt", encoding="utf-8")

    with pytest.raises(WorkspaceError):
        set_flow_state(flow, "synthesis", "ecc", StateEnum.Success)
    assert flow.data["steps"][0]["state"] == StateEnum.Ongoing.value
    assert (step1_dir / "state.json").read_text(encoding="utf-8") == before_state1
    assert (ws / "home" / "flow.json").read_text(encoding="utf-8") == before_flow

    with pytest.raises(WorkspaceError):
        clear_flow_states(flow)
    assert flow.data["steps"][0]["state"] == StateEnum.Ongoing.value

    with pytest.raises(WorkspaceError):
        invalidate_step_and_suffix(flow, "synthesis", "ecc")
    assert flow.data["steps"][0]["state"] == StateEnum.Ongoing.value

    with pytest.raises(WorkspaceError):
        persist_step_results(ws, flow.data["steps"])
    assert (step1_dir / "state.json").read_text(encoding="utf-8") == before_state1

    reset_copy = cast("FlowStepEntry", dict(flow_doc["steps"][0]))
    reset_step_record(reset_copy)
    assert "active_generation_id" not in reset_copy
    assert "manifest_sha256" not in reset_copy


def test_f06_all_resume_selectors_and_post_adoption_agree_on_stale_and_corrupt_steps(
    tmp_path: Path,
):
    ws_dir = tmp_path / "ws"
    (ws_dir / "home").mkdir(parents=True)
    ledger = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "pre_floorplan", "skip_steps": []}
        ),
    )
    syn_dir = ws_dir / recorded_step_directory(ledger["steps"][0])
    pfp_dir = ws_dir / recorded_step_directory(ledger["steps"][1])
    syn_dir.mkdir(parents=True)
    pfp_dir.mkdir(parents=True)

    # Commit synthesis G1, then pre_floorplan built on synthesis G1, then advance synthesis -> G2
    syn_store = GenerationStore(syn_dir, "synthesis")
    s1 = syn_store.prepare_staging("syn_G1")
    (s1 / "net.v").write_text("G1", encoding="utf-8")
    syn_store.commit_generation("syn_G1")

    pfp_store = GenerationStore(pfp_dir, "pre_floorplan")
    p1 = pfp_store.prepare_staging("pfp_1")
    (p1 / "fp.def").write_text("FP", encoding="utf-8")
    p1_commit = pfp_store.commit_generation(
        "pfp_1", upstream_generation_ids={"synthesis": "syn_G1"}
    )

    s2 = syn_store.prepare_staging("syn_G2")
    (s2 / "net.v").write_text("G2", encoding="utf-8")
    s2_commit = syn_store.commit_generation("syn_G2", previous_active_generation_id="syn_G1")

    ledger["steps"][0].update(
        {
            "state": StateEnum.Success.value,
            "active_generation_id": s2_commit.generation_id,
            "manifest_sha256": s2_commit.head.manifest_sha256,
        }
    )
    ledger["steps"][1].update(
        {
            "state": StateEnum.Success.value,
            "active_generation_id": p1_commit.generation_id,
            "manifest_sha256": p1_commit.head.manifest_sha256,
        }
    )
    (ws_dir / "home" / "flow.json").write_text(json.dumps(ledger), encoding="utf-8")
    (ws_dir / "home" / "params.toml").write_text(
        'schema_version = 4\n\n[flow]\nstart = "synthesis"\nend = "pre_floorplan"\n',
        encoding="utf-8",
    )

    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    flow = EngineFlow(ws)
    flow.workspace.flow.path = ws_dir / "home" / "flow.json"
    flow.workspace.flow.data = cast("FlowDocument", ledger)

    # R10-06: Ordinary, bounded, AND `only` selectors MUST ALL require pre_floorplan to re-run!
    assert selected_step_names(flow) == ["pre_floorplan"]
    assert selected_step_names(flow, through="pre_floorplan") == ["pre_floorplan"]
    assert selected_step_names(flow, only="pre_floorplan") == ["pre_floorplan"]
    assert classify_workspace(ws_dir).outcome == "resume"

    # run_only() MUST execute stale pre_floorplan instead of returning no-op ok=True, executed=()!
    called: list[list[str]] = []
    flow.workspace_steps = [
        cast(
            "Any",
            SimpleNamespace(
                name="synthesis",
                tool="yosys",
                directory=syn_dir,
                output=SimpleNamespace(dir=syn_dir / "output"),
            ),
        ),
        cast(
            "Any",
            SimpleNamespace(
                name="pre_floorplan",
                tool="ecc",
                directory=pfp_dir,
                output=SimpleNamespace(dir=pfp_dir / "output"),
            ),
        ),
    ]
    flow.run_steps = (  # type: ignore[method-assign]
        lambda *, steps, **_k: (called.append([s.name for s in steps]), True)[1]
    )
    res_only = run_only(flow, "pre_floorplan")
    assert res_only.ok is True
    assert res_only.executed == ("pre_floorplan",)
    assert called == [["pre_floorplan"]]

    # R10-06: Post-adoption reconcile MUST NOT return "no_op" when target prefix is corrupted!
    corrupted = syn_store.generations_root / "syn_G2" / "net.v"
    corrupted.chmod(0o644)
    corrupted.write_text("XX", encoding="utf-8")
    assert evaluate_resume_eligibility(syn_store).eligible is False
    assert selected_step_names(flow, through="synthesis") == ["synthesis"]
    rec = reconcile_workspace(ws_dir, {"start": "synthesis", "end": "synthesis"})
    assert rec.outcome == "resume"
    _ = run_resume


def test_f17_data_layer_zero_engine_imports_and_built_on_recovers_from_dir_mirror(tmp_path: Path):
    data_root = Path(__file__).resolve().parents[2] / "chipcompiler" / "data"
    violations: list[str] = []
    for py_file in sorted(data_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "chipcompiler.engine" or alias.name.startswith(
                        "chipcompiler.engine."
                    ):
                        violations.append(f"{py_file}: import {alias.name}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (
                    node.module == "chipcompiler.engine"
                    or node.module.startswith("chipcompiler.engine.")
                )
            ):
                violations.append(f"{py_file}: from {node.module}")
    assert violations == []

    step_dir = tmp_path / "02_placement_ecc"
    step_dir.mkdir()
    store = GenerationStore(step_dir, "placement")
    stg = store.prepare_staging("att_p1")
    write_response(stg, _make_response("placement", "att_p1"))
    store.commit_generation("att_p1")
    (step_dir / "rsp.json").mkdir()
    assert _built_on(step_dir, {"01_synthesis_ecc"}) is False
