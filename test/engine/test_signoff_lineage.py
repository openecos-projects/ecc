"""Tests for Phase 1 continuation signoff, Phase 2 lineage resolution, and handoff scopes."""

import json
import shutil
from pathlib import Path

from chipcompiler.cli import main as cli_main
from chipcompiler.data import OriginDesign, StateEnum, Workspace
from chipcompiler.engine.signoff import SignoffPackageOptions
from chipcompiler.engine.signoff.assessment import build_signoff_assessment
from chipcompiler.engine.signoff.export import inspect_signoff_package
from chipcompiler.engine.signoff.lineage import find_lineage_dependents, resolve_signoff_lineage
from chipcompiler.engine.workspace.paths import replace_path_prefix, rewrite_workspace_json_paths
from chipcompiler.engine.workspace.provenance import (
    build_upstream_provenance,
    write_upstream_provenance,
)
from chipcompiler.project import mutate_project_manifest
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.utility import file_digest
from test.flow_fixture import step_fields
from test.test_signoff_package import _make_engine_flow, _make_signoff_workspace


def _init_project_with_parent(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    assert cli_main.run(["init", str(project), "--design-name", "gcd"]) == 0
    parent_src = _make_signoff_workspace(tmp_path)
    parent_dir = project / "ws_parent"
    shutil.move(str(parent_src), str(parent_dir))
    rewrite_workspace_json_paths(
        parent_dir, lambda val: replace_path_prefix(val, str(parent_src), str(parent_dir))
    )
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "ws_parent",
            "workspace_path": str(parent_dir),
        },
    )
    return project, parent_dir


def _make_bounded_late_stage_child(
    project: Path, parent_dir: Path, name: str = "ws_rcx", *, start: str = "rcx"
) -> Path:
    stages = ("rcx", "sta", "power_analysis", "harden")
    stages = stages[stages.index(start) :]
    child_dir = project / name
    (child_dir / "home").mkdir(parents=True)
    (child_dir / "origin").mkdir(parents=True)
    shutil.copytree(parent_dir / "config", child_dir / "config")
    shutil.copy2(parent_dir / "home" / "params.toml", child_dir / "home" / "params.toml")
    shutil.copy2(parent_dir / "origin" / "gcd.sdc", child_dir / "origin" / "gcd.sdc")
    shutil.copy2(
        parent_dir / "filler_ecc" / "output" / "gcd_filler.v.gz",
        child_dir / "origin" / "gcd_filler.v.gz",
    )
    shutil.copy2(
        parent_dir / "filler_ecc" / "output" / "gcd_filler.def.gz",
        child_dir / "origin" / "gcd_filler.def.gz",
    )
    for step in stages:
        step_dir = step_fields(step, "ecc")["directory"]
        shutil.copytree(parent_dir / step_dir, child_dir / step_dir)
    (child_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": step,
                        "tool": "ecc",
                        "state": StateEnum.Success.value,
                        **step_fields(step, "ecc"),
                    }
                    for step in stages
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (child_dir / "home" / "checklist.json").write_text(
        json.dumps({"schema_version": 3, "kind": "signoff_checklist", "checklist": []}),
        encoding="utf-8",
    )
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": name,
            "workspace_path": str(child_dir),
            "source_workspace_id": "ws_parent",
            "branch_from": {"source_workspace_id": "ws_parent", "source_step": start},
        },
    )
    return child_dir


def _child_workspace(child_dir: Path) -> Workspace:
    ws = Workspace(directory=child_dir)
    ws.design = OriginDesign(
        name="gcd",
        top_module="gcd",
        origin_verilog=child_dir / "origin" / "gcd_filler.v.gz",
        origin_def=child_dir / "origin" / "gcd_filler.def.gz",
    )
    ws.pdk.sdc = child_dir / "origin" / "gcd.sdc"
    ws.config = {
        "db": child_dir / "config" / "db_ecc.json",
        "rcx": child_dir / "config" / "rcx_ecc.json",
        "sta": child_dir / "config" / "sta_ecc.json",
    }
    ws.flow.path = child_dir / "home" / "flow.json"
    ws.flow.data = json.loads(ws.flow.path.read_text(encoding="utf-8"))
    return ws


def test_bounded_late_stage_workspace_exports_via_hash_verified_lineage(tmp_path):
    project, parent_dir = _init_project_with_parent(tmp_path)
    child_dir = _make_bounded_late_stage_child(project, parent_dir)
    child_ws = _child_workspace(child_dir)

    lineage = resolve_signoff_lineage(child_ws, resolve_lineage=True)
    assert lineage.package_scope == "bounded_with_lineage"
    assert lineage.source_workspace_id == "ws_parent"
    assert not lineage.has_blocking_issues
    for step in ("routing", "filler", "drc", "lvs", "post_route_lec"):
        assert step in lineage.resolved_steps
        assert lineage.resolved_steps[step].workspace_id == "ws_parent"
    assert lineage.resolved_synthesis_verilog is not None
    assert lineage.resolved_origin_rtl is not None

    from chipcompiler.engine import EngineFlow

    result = EngineFlow(child_ws).collect_signoff_package(SignoffPackageOptions(archive=True))
    assert result.ok is True
    assert result.archive_path is not None and Path(result.archive_path).is_file()

    package_dir = Path(result.package_dir)
    summary = json.loads((package_dir / "summary.json").read_text(encoding="utf-8"))
    manifest = json.loads((package_dir / "manifest.json").read_text(encoding="utf-8"))
    assert summary["provenance"]["packageScope"] == "bounded_with_lineage"
    assert summary["provenance"]["sourceWorkspaceId"] == "ws_parent"
    assert summary["provenance"]["resolvedFromLineage"] is True
    assert summary["synthesis"]["verilog"] == "synthesis/gcd.v.gz"
    assert (package_dir / "synthesis" / "gcd.v.gz").is_file()
    assert (package_dir / "final" / "design" / "gcd.gds").is_file()
    assert (package_dir / "final" / "reports" / "post_route_lec" / "result.json").is_file()
    inherited_entries = [item for item in manifest["files"] if item.get("inherited")]
    assert any(item["source_workspace_id"] == "ws_parent" for item in inherited_entries)

    # inspect_signoff_package and build_signoff_assessment report non-blocked + provenance.
    review = inspect_signoff_package(child_ws)
    assert review["status"] in {"ready", "attention"}
    assert review["provenance"]["packageScope"] == "bounded_with_lineage"

    # Parent delete safety helper detects bounded dependent.
    assert find_lineage_dependents(project, "ws_parent") == ["ws_rcx"]


def test_bounded_late_stage_workspace_blocks_on_hash_mismatch_or_missing_parent(tmp_path):
    project, parent_dir = _init_project_with_parent(tmp_path)
    child_dir = _make_bounded_late_stage_child(project, parent_dir)
    child_ws = _child_workspace(child_dir)

    # Tamper with child's entry DEF so SHA-256 no longer matches parent filler output.
    (child_dir / "origin" / "gcd_filler.def.gz").write_bytes(b"TAMPERED-ENTRY-DEF")
    lineage = resolve_signoff_lineage(child_ws, resolve_lineage=True)
    assert lineage.has_blocking_issues
    assert lineage.issues[0].code == "lineage_digest_mismatch"

    checklist = rebuild_home_checklist(child_ws, persist=False)
    assert checklist["status"] == "blocked"
    assert any(
        item["id"] == "provenance.lineage_digest_mismatch" and item["blocked"]
        for item in checklist["checklist"]
    )

    from chipcompiler.engine import EngineFlow

    result = EngineFlow(child_ws).collect_signoff_package(SignoffPackageOptions(archive=False))
    assert result.ok is False

    # Restore hash match, then remove parent workspace -> must still block fail-closed.
    shutil.copy2(
        parent_dir / "filler_ecc" / "output" / "gcd_filler.def.gz",
        child_dir / "origin" / "gcd_filler.def.gz",
    )
    shutil.rmtree(parent_dir)
    missing_lineage = resolve_signoff_lineage(child_ws, resolve_lineage=True)
    assert missing_lineage.has_blocking_issues
    assert missing_lineage.issues[0].code == "lineage_ancestor_missing"
    missing_checklist = rebuild_home_checklist(child_ws, persist=False)
    assert missing_checklist["status"] == "blocked"


def test_continuation_fork_blocks_when_inherited_filler_layout_is_modified(tmp_path):
    project, parent_dir = _init_project_with_parent(tmp_path)
    cont_dir = project / "ws_cont"
    shutil.copytree(parent_dir, cont_dir)
    rewrite_workspace_json_paths(
        cont_dir, lambda val: replace_path_prefix(val, str(parent_dir), str(cont_dir))
    )
    ws = _make_engine_flow(cont_dir).workspace
    prov = build_upstream_provenance(
        ws,
        mode="continuation",
        source_workspace_id="ws_parent",
        source_workspace_path=parent_dir,
        branch_step="sta",
        entry_step="sta",
        end_step="harden",
        inherited_step_names=(
            "synthesis",
            "routing",
            "drc",
            "lvs",
            "filler",
            "post_route_lec",
            "rcx",
        ),
    )
    write_upstream_provenance(cont_dir, prov)
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "ws_cont",
            "workspace_path": str(cont_dir),
            "source_workspace_id": "ws_parent",
        },
    )

    # Continuation fork is independent from parent deletion.
    assert find_lineage_dependents(project, "ws_parent") == []

    # Unmodified inherited filler layout passes signoff cleanly.
    from chipcompiler.engine import EngineFlow

    clean_result = EngineFlow(ws).collect_signoff_package(SignoffPackageOptions(archive=False))
    assert clean_result.ok is True
    summary = json.loads(
        (Path(clean_result.package_dir) / "summary.json").read_text(encoding="utf-8")
    )
    assert summary["provenance"]["packageScope"] == "continued_from_step"

    # Tampering with inherited filler DEF blocks signoff export.
    (cont_dir / "filler_ecc" / "output" / "gcd_filler.def.gz").write_bytes(b"MODIFIED-AFTER-FORK")
    tampered_checklist = rebuild_home_checklist(ws, persist=False)
    assert tampered_checklist["status"] == "blocked"
    assert any(
        item["id"] == "provenance.inherited_layout_modified" and item["blocked"]
        for item in tampered_checklist["checklist"]
    )
    tampered_result = EngineFlow(ws).collect_signoff_package(SignoffPackageOptions(archive=False))
    assert tampered_result.ok is False


def test_external_post_synthesis_handoff_exports_cleanly_while_external_late_stage_blocks(tmp_path):
    # Case A: External post-synthesis entry starting before routing (floorplan..harden, no ancestor)
    ws_dir = _make_signoff_workspace(tmp_path / "handoff")
    flow_path = ws_dir / "home" / "flow.json"
    flow_data = json.loads(flow_path.read_text(encoding="utf-8"))
    flow_data["steps"] = [
        {
            "name": "floorplan",
            "tool": "ecc",
            "state": StateEnum.Success.value,
            **step_fields("floorplan", "ecc"),
        },
        *[step for step in flow_data["steps"] if step["name"] != "synthesis"],
    ]
    flow_path.write_text(json.dumps(flow_data, indent=2), encoding="utf-8")
    # Update LEC golden hash to origin/gcd.v since there is no synthesis step.
    origin_v = ws_dir / "origin" / "gcd.v"
    lec_path = ws_dir / "post_route_lec_kepler_formal" / "output" / "gcd_post_route_lec_result.json"
    lec_payload = json.loads(lec_path.read_text(encoding="utf-8"))
    gd = file_digest(origin_v)
    assert gd is not None
    lec_payload.update(
        golden_verilog=str(origin_v),
        golden_sha256=gd[0],
        golden_size_bytes=gd[1],
    )
    lec_path.write_text(json.dumps(lec_payload, indent=2), encoding="utf-8")

    engine_flow = _make_engine_flow(ws_dir)
    result = engine_flow.collect_signoff_package(SignoffPackageOptions(archive=False))
    assert result.ok is True
    summary = json.loads((Path(result.package_dir) / "summary.json").read_text(encoding="utf-8"))
    assert summary["provenance"]["packageScope"] == "post_synthesis_handoff"
    assert "synthesis" not in summary
    assessment = build_signoff_assessment(engine_flow.workspace)
    assert assessment["status"] in {"ready", "attention"}
    assert assessment["provenance"]["packageScope"] == "post_synthesis_handoff"

    # Case B: External late-stage DEF entry after routing (rcx..harden, no ancestor) must block.
    late_dir = tmp_path / "external_late"
    (late_dir / "home").mkdir(parents=True)
    (late_dir / "origin").mkdir(parents=True)
    shutil.copytree(ws_dir / "config", late_dir / "config")
    shutil.copy2(ws_dir / "home" / "params.toml", late_dir / "home" / "params.toml")
    shutil.copy2(ws_dir / "origin" / "gcd.sdc", late_dir / "origin" / "gcd.sdc")
    shutil.copy2(ws_dir / "origin" / "gcd.v", late_dir / "origin" / "gcd.v")
    (late_dir / "origin" / "gcd.def").write_text("VERSION 5.8 ;\n", encoding="utf-8")
    for step_dir in ("rcx_ecc", "sta_ecc", "harden_ecc"):
        shutil.copytree(ws_dir / step_dir, late_dir / step_dir)
    (late_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": step,
                        "tool": "ecc",
                        "state": StateEnum.Success.value,
                        **step_fields(step, "ecc"),
                    }
                    for step in ("rcx", "sta", "harden")
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    late_ws = _make_engine_flow(late_dir).workspace
    late_ws.design.origin_def = late_dir / "origin" / "gcd.def"
    late_checklist = rebuild_home_checklist(late_ws, persist=False)
    assert late_checklist["status"] == "blocked"
    from chipcompiler.engine import EngineFlow

    late_result = EngineFlow(late_ws).collect_signoff_package(SignoffPackageOptions(archive=False))
    assert late_result.ok is False
