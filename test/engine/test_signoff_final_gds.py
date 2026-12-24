"""Final GDS selection, live evidence and signoff consumer agreement."""

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli.command_handlers import signoff_check
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.data import POST_HARDEN_GDS_STEPS, StateEnum, StepEnum, ToolName
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.handshake import RSP_FILE, ResponseStatus, load_response, write_response
from chipcompiler.data.step import StepDirectories, new_step_directory
from chipcompiler.engine.signoff import SignoffPackageOptions
from chipcompiler.engine.signoff.export import (
    SignoffExportError,
    export_signoff_package_archive,
    inspect_signoff_package,
)
from chipcompiler.engine.signoff.final_gds import evaluate_final_gds
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.workspace.paths import replace_path_prefix, rewrite_workspace_json_paths
from chipcompiler.engine.workspace.provenance import (
    build_upstream_provenance,
    write_upstream_provenance,
)
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.gds_merge import GdsMergeOutcome, gds_merge_metadata_path
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.utility import file_digest
from test.engine.test_signoff_lineage import (
    _child_workspace,
    _init_project_with_parent,
    _make_bounded_late_stage_child,
)
from test.flow_fixture import publish_response, step_fields
from test.test_signoff_package import (
    _add_dummy_fill,
    _make_engine_flow,
    _make_signoff_workspace,
    _write_json,
)


def _physical_check(monkeypatch, workspace):
    monkeypatch.setattr(signoff_check, "resolve_loaded_workspace", lambda *_: (workspace, None))
    monkeypatch.setattr(signoff_check, "workspace_display", lambda *_: workspace.directory.name)
    result = signoff_check.check(
        SimpleNamespace(profile="physical_signoff"),
        CommandContext("", None, "", None, OutputMode.JSON),
    )
    gate = next(row for row in result.records if row.get("gate") == "final_gds_available")
    return result.exit_code, gate


def _filler(root: Path) -> Path:
    return StepDirectories.at(root).path(StepEnum.FILLER.value) / "output" / "gcd_filler.gds"


@pytest.mark.parametrize("recorded", [False, True])
def test_filler_identity_shared_by_physical_check_and_package(tmp_path, monkeypatch, recorded):
    root = _make_signoff_workspace(tmp_path)
    flow = _make_engine_flow(root)
    gds = _filler(root)
    gds.write_bytes(b"filler, not harden")
    digest = file_digest(gds)
    assert digest is not None
    sha256, size = digest
    receipt = None
    if recorded:
        _write_json(
            gds_merge_metadata_path(gds), GdsMergeOutcome("complete", 4, 0, sha256).to_dict()
        )
        receipt = publish_response(root, gds.parent.parent.name)
    _, gate = _physical_check(monkeypatch, flow.workspace)
    assert (gate["status"], gate["source_step"], gate["source"], gate["sha256"], gate["bytes"]) == (
        "pass",
        "filler",
        gds.relative_to(root).as_posix(),
        sha256,
        size,
    )
    result = flow.collect_signoff_package(SignoffPackageOptions(archive=False))
    assert result.ok and result.manifest_path
    manifest = json.loads(Path(result.manifest_path).read_text())
    entry = next(item for item in manifest["files"] if item["role"] == "final.design.gds")
    assert (manifest["gds_source_step"], entry["source"], entry["sha256"], entry["size_bytes"]) == (
        gate["source_step"],
        gate["source"],
        sha256,
        size,
    )
    if recorded:
        assert receipt is not None
        assert gate["attempt_id"] == manifest["gds_attempt_id"] == receipt.attempt_id
    else:
        assert "attempt_id" not in gate and "gds_attempt_id" not in manifest


@pytest.mark.parametrize(
    ("damage", "status", "reason"),
    [
        ("missing", "unknown", "artifact_unavailable"),
        ("empty", "unknown", "artifact_unavailable"),
        ("replaced", "fail", "final_gds_digest_mismatch"),
        ("corrupt_merge", "fail", "final_gds_digest_mismatch"),
        ("corrupt_receipt", "fail", "final_gds_receipt_invalid"),
        ("failed_receipt", "fail", "final_gds_receipt_invalid"),
        ("symlink", "fail", "artifact_outside_workspace"),
    ],
)
def test_bad_filler_blocks_export_even_with_harden_gds(
    tmp_path, monkeypatch, damage, status, reason
):
    root = _make_signoff_workspace(tmp_path)
    flow = _make_engine_flow(root)
    gds = _filler(root)
    step = gds.parent.parent
    if damage == "missing":
        gds.unlink()
    elif damage == "empty":
        gds.write_bytes(b"")
    elif damage == "replaced":
        digest = file_digest(gds)
        assert digest is not None
        _write_json(
            gds_merge_metadata_path(gds), GdsMergeOutcome("complete", 4, 0, digest[0]).to_dict()
        )
        gds.write_bytes(b"changed")
    elif damage == "corrupt_merge":
        gds_merge_metadata_path(gds).write_text("{")
    elif damage == "corrupt_receipt":
        (step / RSP_FILE).write_text("{")
    elif damage == "failed_receipt":
        publish_response(root, step.name)
        response = load_response(step)
        assert response is not None
        write_response(step, replace(response, status=ResponseStatus.FAILED))
    else:
        gds.rename(step / "other.gds")
        gds.symlink_to(step / "other.gds")

    _, gate = _physical_check(monkeypatch, flow.workspace)
    assert (gate["status"], gate["reason"], gate["source_step"]) == (status, reason, "filler")
    checklist = rebuild_home_checklist(flow.workspace, persist=False)
    item = next(i for i in checklist["checklist"] if i["id"] == "artifact.final.gds")
    assert (item["blocked"], item["source"]["reason"]) == (True, reason)
    result = flow.collect_signoff_package(SignoffPackageOptions(archive=False))
    assert not result.ok
    assert any(issue.required and issue.label == "final.design.gds" for issue in result.issues)
    assert not (Path(result.package_dir) / "final/design/gcd.gds").exists()
    with pytest.raises(SignoffExportError, match="artifact.final.gds"):
        export_signoff_package_archive(flow.workspace, str(tmp_path / "release.tar.gz"))


@pytest.mark.parametrize("step", POST_HARDEN_GDS_STEPS)
@pytest.mark.parametrize(
    "state", ["Success", "Skipped", "Failed", "Incomplete", "Ongoing", "Unstart"]
)
def test_last_enabled_producer_never_downgrades(tmp_path, step, state):
    steps = []
    for index, name in enumerate(("filler", *POST_HARDEN_GDS_STEPS)):
        tool = ToolName.ECC if not index else ToolName.KLAYOUT
        directory = new_step_directory(name, tool, index=index + 1)
        steps.append(
            {"name": name, "state": state if name == step else "Success", "directory": directory}
        )
        output = tmp_path / directory / "output"
        output.mkdir(parents=True)
        (output / f"top_{name}.gds").write_text(name)
        if name == step:
            break
    verdict = evaluate_final_gds(tmp_path, flow_steps=steps)
    if state in {"Success", "Skipped"}:
        assert verdict.path is not None
        expected = steps[-2 if state == "Skipped" else -1]
        assert (
            verdict.status,
            verdict.source_step,
            verdict.step_directory,
            verdict.path.read_text(),
        ) == (
            "available",
            expected["name"],
            expected["directory"],
            expected["name"],
        )
    else:
        assert (verdict.status, verdict.reason, verdict.source_step, verdict.path) == (
            "missing",
            "final_gds_step_not_complete",
            step,
            None,
        )


@pytest.mark.parametrize("step", POST_HARDEN_GDS_STEPS)
@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("malformed", "final_gds_metadata_invalid"),
        ("invalid_output", "final_gds_metadata_invalid"),
        ("escape", "artifact_outside_workspace"),
        ("failed", "final_gds_checklist_failed"),
        ("blocked", "final_gds_checklist_failed"),
    ],
)
def test_post_harden_evidence_overrides_default_file(tmp_path, step, damage, reason):
    record = {"name": step, "state": "Success", **step_fields(step, ToolName.KLAYOUT)}
    directory = tmp_path / record["directory"]
    (directory / "output").mkdir(parents=True)
    (directory / "output" / f"top_{step}.gds").write_text("stale")
    metadata = directory / "feature" / f"{step}.step.json"
    if damage == "malformed":
        metadata.parent.mkdir()
        metadata.write_text("{")
    elif damage in {"escape", "invalid_output"}:
        _write_json(metadata, {"output_gds": "../../outside.gds" if damage == "escape" else None})
    else:
        item = {"id": f"artifact.{step}.gds", "state": damage, "blocked": damage == "blocked"}
        _write_json(directory / CHECKLIST_FILENAME, {"checklist": [item]})
    verdict = evaluate_final_gds(tmp_path, flow_steps=[record], design="top")
    assert (verdict.status, verdict.reason, verdict.source_step) == ("invalid", reason, step)


def test_declared_post_harden_output_is_packaged(tmp_path, monkeypatch):
    root = _make_signoff_workspace(tmp_path)
    default = _add_dummy_fill(root, StateEnum.Success)
    custom = default.with_name("published.gds")
    custom.write_bytes(b"published")
    directory = default.parent.parent
    _write_json(directory / "feature/dummy_fill.step.json", {"output_gds": "output/published.gds"})
    flow = _make_engine_flow(root)
    _, gate = _physical_check(monkeypatch, flow.workspace)
    assert (gate["source_step"], gate["source"]) == (
        "dummy_fill",
        custom.relative_to(root).as_posix(),
    )
    result = flow.collect_signoff_package(SignoffPackageOptions(archive=False))
    assert result.ok
    assert file_digest(Path(result.package_dir) / "final/design/gcd.gds") == (
        gate["sha256"],
        gate["bytes"],
    )


def test_post_harden_metadata_cannot_claim_another_steps_gds(tmp_path, monkeypatch):
    root = _make_signoff_workspace(tmp_path)
    filler_gds = _filler(root)
    filler_gds.write_bytes(b"data")
    dummy_gds = _add_dummy_fill(root, StateEnum.Success)
    dummy_gds.write_bytes(b"filled")
    dummy_dir = dummy_gds.parent.parent
    cross_step_rel = f"../{filler_gds.relative_to(root).as_posix()}"
    _write_json(dummy_dir / "feature/dummy_fill.step.json", {"output_gds": cross_step_rel})

    flow = _make_engine_flow(root)
    code, gate = _physical_check(monkeypatch, flow.workspace)
    assert (code, gate["status"], gate["reason"], gate["source_step"]) == (
        6,
        "fail",
        "final_gds_metadata_invalid",
        "dummy_fill",
    )
    assert gate["source"] != filler_gds.relative_to(root).as_posix()

    review = inspect_signoff_package(flow.workspace)
    assert review["status"] == "blocked"
    assert any(
        detail.get("label") == "Final GDS"
        and detail.get("state") == "failed"
        and "output directory" in detail.get("reason", "")
        for risk in review["risks"]
        for detail in risk["details"]
    )

    result = flow.collect_signoff_package(SignoffPackageOptions(archive=False))
    assert not result.ok
    assert "artifact.final.gds" in result.missing_required
    assert not (Path(result.package_dir) / "final/design/gcd.gds").exists()
    with pytest.raises(SignoffExportError, match="artifact.final.gds"):
        export_signoff_package_archive(flow.workspace, str(tmp_path / "release.tar.gz"))


def test_bounded_child_inherits_only_verified_filler(tmp_path, monkeypatch):
    project, parent = _init_project_with_parent(tmp_path)
    _add_dummy_fill(parent, StateEnum.Success)
    child = _child_workspace(_make_bounded_late_stage_child(project, parent))
    gds = _filler(parent)
    _, gate = _physical_check(monkeypatch, child)
    assert (gate["status"], gate["source_step"], gate["source"]) == (
        "pass",
        "filler",
        f"ws_parent/{gds.relative_to(parent).as_posix()}",
    )
    assert child.design.origin_def is not None
    child.design.origin_def.write_bytes(b"modified handoff")
    _, gate = _physical_check(monkeypatch, child)
    assert (gate["status"], gate["reason"]) == ("fail", "final_gds_lineage_invalid")
    shutil.rmtree(parent)
    _, gate = _physical_check(monkeypatch, child)
    assert (gate["status"], gate["reason"]) == ("fail", "final_gds_lineage_invalid")


def test_continuation_owns_local_copy_but_modification_fails_physical_signoff(
    tmp_path, monkeypatch
):
    project, parent = _init_project_with_parent(tmp_path)
    root = project / "continued"
    shutil.copytree(parent, root)
    rewrite_workspace_json_paths(
        root, lambda value: replace_path_prefix(value, str(parent), str(root))
    )
    workspace = _make_engine_flow(root).workspace
    provenance = build_upstream_provenance(
        workspace,
        mode="continuation",
        source_workspace_id=parent.name,
        source_workspace_path=parent,
        branch_step="rcx",
        entry_step="rcx",
        end_step="harden",
        inherited_step_names=("filler",),
    )
    write_upstream_provenance(root, provenance)
    gds = _filler(root)
    verdict = evaluate_final_gds(
        root,
        flow_steps=workspace.flow.steps(),
        lineage=resolve_signoff_lineage(workspace),
    )
    assert (verdict.inherited, verdict.source_workspace_id, verdict.path, verdict.display_path) == (
        True,
        parent.name,
        gds,
        gds.relative_to(root).as_posix(),
    )
    # Supply passing physical checker evidence so only Final GDS can change the exit code.
    for name, metrics in {
        "drc": ["drc_count"],
        "lvs": ["lvs_count"],
        "sta": ["sta_setup_violation_count", "sta_hold_violation_count"],
    }.items():
        metrics_path = build_step(workspace, name, None, None).analysis.qor_metrics
        assert metrics_path is not None
        _write_json(
            metrics_path,
            {
                "schema_version": 3,
                "step": name,
                "tool": "ecc",
                "status": "success",
                "metrics": [{"id": metric, "value": 0, "unit": "count"} for metric in metrics],
            },
        )
    code, gate = _physical_check(monkeypatch, workspace)
    assert (code, gate["status"]) == (0, "pass")
    gds.write_bytes(b"modified after fork")
    code, gate = _physical_check(monkeypatch, workspace)
    assert (code, gate["status"], gate["reason"]) == (6, "fail", "final_gds_lineage_invalid")
