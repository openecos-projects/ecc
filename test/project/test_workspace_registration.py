import json
from contextlib import contextmanager

import chipcompiler.project.api as project_api
from chipcompiler.engine.workspace import project as creation
from chipcompiler.project import create_project_manifest, mutate_project_manifest


def test_manifest_mutation_without_timestamp_keeps_audit_timestamp(tmp_path):
    workspace = tmp_path / "experiment"
    (workspace / "home").mkdir(parents=True)
    (workspace / "home" / "flow.json").write_text(json.dumps({"schema_version": 3, "steps": []}))
    create_project_manifest(tmp_path, "Demo", "gcd", now="2026-01-01T00:00:00Z")
    mutate_project_manifest(
        tmp_path,
        {
            "type": "register_workspace",
            "workspace_id": "experiment",
            "workspace_path": str(workspace),
            "name": "Experiment",
        },
    )

    updated = mutate_project_manifest(
        tmp_path,
        {"type": "archive_workspace", "workspace_id": "experiment"},
    )

    assert updated["updated_at"]
    assert updated["workspaces"][0]["updated_at"]


def test_project_workspace_acquires_workspace_lock_before_manifest_lock(tmp_path, monkeypatch):
    create_project_manifest(tmp_path, "Demo", "gcd", now="2026-01-01T00:00:00Z")
    events = []

    @contextmanager
    def marked_lock(name):
        events.append(f"{name}:acquire")
        yield

    monkeypatch.setattr(creation, "manifest_lock", lambda _project: marked_lock("manifest"))
    monkeypatch.setattr(
        "chipcompiler.utility.workspace_lock.workspace_lock",
        lambda _target: marked_lock("workspace"),
    )
    monkeypatch.setattr(
        "chipcompiler.engine.workspace.lifecycle._create_workspace_from_spec",
        lambda *_args: object(),
    )
    monkeypatch.setattr(creation, "update_manifest_locked", lambda *_args: True)

    project_api.create_project_workspace(
        tmp_path,
        tmp_path / "experiment",
        {},
        {},
        command_id="create-1",
    )

    assert events == ["workspace:acquire", "manifest:acquire"]
