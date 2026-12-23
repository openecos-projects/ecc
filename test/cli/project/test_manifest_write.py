#!/usr/bin/env python

import json

from chipcompiler.project.manifest_write import (
    append_workspace_entry,
    build_manifest_document,
    pre_register_workspace,
    remove_workspace_registration,
    update_manifest,
    write_manifest_if_absent,
)


def _write_manifest(project_dir, document):
    path = project_dir / "project.json"
    path.write_text(json.dumps(document))
    return path


def _minimal_document(project_dir, **overrides):
    document = {
        "schema_version": 1,
        "design_name": "gcd",
        "root_path": str(project_dir),
        "workspaces": [],
    }
    document.update(overrides)
    return document


def test_write_manifest_if_absent_wins_and_loses_race(tmp_path):
    document = build_manifest_document(
        str(tmp_path),
        design_name="gcd",
        base_design={"pdk": "ics55", "parameters": {"design": "gcd"}},
        workspace_id="default",
        workspace_path=str(tmp_path / "default"),
        start_step="synthesis",
        end_step="filler",
    )
    assert write_manifest_if_absent(str(tmp_path), document) is True
    assert write_manifest_if_absent(str(tmp_path), document) is False

    written = json.loads((tmp_path / "project.json").read_text())
    assert written["schema_version"] == 1
    assert written["design_name"] == "gcd"
    assert written["root_path"] == str(tmp_path)
    assert written["qor_baseline"]["workspace_id"] == "default"
    (entry,) = written["workspaces"]
    assert entry["workspace_id"] == "default"
    assert entry["start_step"] == "synthesis"
    assert entry["end_step"] == "filler"
    assert entry["status"] == "running"


def test_update_manifest_preserves_unrelated_fields(tmp_path):
    document = build_manifest_document(
        str(tmp_path),
        design_name="gcd",
        base_design={"parameters": {"design": "gcd"}},
        workspace_id="default",
        workspace_path=str(tmp_path / "default"),
        start_step="synthesis",
        end_step="filler",
    )
    write_manifest_if_absent(str(tmp_path), document)

    def mutate(doc):
        doc["workspaces"][0]["status"] = "success"
        doc["custom_gui_field"] = {"kept": True}

    assert update_manifest(str(tmp_path), mutate) is True

    written = json.loads((tmp_path / "project.json").read_text())
    assert written["workspaces"][0]["status"] == "success"
    assert written["custom_gui_field"] == {"kept": True}


def test_update_manifest_missing_file_returns_false(tmp_path):
    assert update_manifest(str(tmp_path), lambda doc: None) is False


def test_rollback_of_unknown_workspace_keeps_existing_entries(tmp_path):
    document = build_manifest_document(
        str(tmp_path),
        design_name="gcd",
        base_design={"parameters": {"design": "gcd"}},
        workspace_id="default",
        workspace_path=str(tmp_path / "default"),
        start_step="synthesis",
        end_step="filler",
    )
    write_manifest_if_absent(str(tmp_path), document)

    assert remove_workspace_registration(str(tmp_path), "unknown") is True
    written = json.loads((tmp_path / "project.json").read_text())
    assert written["workspaces"] == document["workspaces"]


def test_pre_register_workspace_writes_a_manifest_entry_before_workspace_creation(tmp_path):
    from chipcompiler.cli.project.config import ProjectConfig

    cfg = ProjectConfig(
        design_name="gcd",
        design_top="gcd",
        design_clock_port="clk",
        design_frequency_mhz=100.0,
        design_netlist="input/gcd.v",
        design_def="input/gcd.def",
        pdk_name="ics55",
        flow_preset="rtl2gds",
        project_dir=str(tmp_path),
    )

    result = pre_register_workspace(
        str(tmp_path),
        cfg=cfg,
        pdk_root="/pdk",
        workspace_id="cts-only",
        workspace_path=str(tmp_path / "cts-only"),
        flow_config={"start_step": "cts", "end_step": "cts"},
    )

    assert result == "registered"
    assert not (tmp_path / "cts-only").exists()
    document = json.loads((tmp_path / "project.json").read_text())
    entry = document["workspaces"][0]
    assert entry["workspace_id"] == "cts-only"
    assert entry["start_step"] == "cts"
    assert entry["end_step"] == "cts"
    assert entry["status"] == "not_started"
    assert "input_snapshot" not in entry


def test_update_manifest_preserves_interleaved_unrelated_change(tmp_path):
    document = build_manifest_document(
        str(tmp_path),
        design_name="gcd",
        base_design={"parameters": {"design": "gcd"}},
        workspace_id="default",
        workspace_path=str(tmp_path / "default"),
        start_step="synthesis",
        end_step="filler",
    )
    write_manifest_if_absent(str(tmp_path), document)

    def mutate(doc):
        # A concurrent writer lands an unrelated edit mid-update.
        fresh = json.loads((tmp_path / "project.json").read_text())
        fresh["custom_gui_field"] = {"concurrent": True}
        (tmp_path / "project.json").write_text(json.dumps(fresh))
        doc["workspaces"][0]["status"] = "failed"

    assert update_manifest(str(tmp_path), mutate) is True

    written = json.loads((tmp_path / "project.json").read_text())
    # Both our status change and the interleaved GUI edit survive.
    assert written["workspaces"][0]["status"] == "failed"
    assert written["custom_gui_field"] == {"concurrent": True}


def test_reregistration_updates_only_target_status_and_timestamps(tmp_path, create_flow_json):
    document = build_manifest_document(
        str(tmp_path),
        design_name="gcd",
        base_design={"parameters": {"design": "gcd"}},
        workspace_id="default",
        workspace_path=str(tmp_path / "default"),
        start_step="synthesis",
        end_step="filler",
    )
    document["workspaces"].append(
        {"workspace_id": "other", "workspace_path": "other", "status": "failed"}
    )
    write_manifest_if_absent(str(tmp_path), document)
    create_flow_json(
        tmp_path / "default",
        [
            {"name": "synthesis", "tool": "yosys", "state": "Success"},
            {"name": "filler", "tool": "ecc", "state": "Success"},
        ],
    )
    timestamp = "2026-03-01T00:00:00Z"
    assert (
        append_workspace_entry(
            str(tmp_path),
            workspace_id="default",
            name="default",
            workspace_path="default",
            start_step="synthesis",
            end_step="filler",
            status="not_started",
            now=timestamp,
        )
        == "existing"
    )
    document["updated_at"] = timestamp
    document["workspaces"][0].update(status="success", updated_at=timestamp)
    assert json.loads((tmp_path / "project.json").read_text()) == document


def test_update_manifest_degrades_when_lock_is_unopenable(tmp_path):
    _write_manifest(tmp_path, _minimal_document(tmp_path))
    # A directory at the lock path: flock cannot be taken — degrade to
    # False (callers warn/roll back), never an uncaught OSError.
    (tmp_path / ".manifest.lock").mkdir()

    assert update_manifest(str(tmp_path), lambda document: None) is False
