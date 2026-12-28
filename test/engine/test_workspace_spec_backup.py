from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.data.step import unindexed_step_directory
from test.engine._workspace_spec import shared_fixture as _shared_fixture


def test_workspace_spec_update_retain_backup_preserves_replaced_generation(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.data.parameter import load_parameter
    from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import (
        read_engineering_snapshot,
        read_engineering_snapshot_from_directory,
    )

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings, "create-1")
    before = read_engineering_snapshot(created)
    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["design"]["clockPort"] = "clock"

    first = update_workspace_from_spec(
        target,
        before["workspaceRevision"],
        updated_spec,
        bindings,
        "retain-update-1",
        retain_backup=True,
    )

    backup = tmp_path / ".workspace.replace-backup-1"
    assert first.backup_directory == backup
    assert backup.is_dir()
    # The new generation stands at the original path on the same lineage.
    after = read_engineering_snapshot(first.workspace)
    assert after["workspaceId"] == before["workspaceId"]
    assert after["workspaceRevision"] == before["workspaceRevision"] + 1
    assert after["cause"] == "workspace.updated"
    assert first.workspace.parameters.data["clock"] == "clock"
    # The backup is the replaced generation, old snapshot and config included.
    retained = read_engineering_snapshot_from_directory(backup)
    assert retained["workspaceId"] == before["workspaceId"]
    assert retained["workspaceRevision"] == before["workspaceRevision"]
    assert retained["cause"] == "workspace.created"
    assert load_parameter(backup / "home" / "params.toml").data["clock"] == "clk"

    # An idempotent retry neither recreates nor re-reports the backup.
    retry = update_workspace_from_spec(
        target,
        before["workspaceRevision"],
        updated_spec,
        bindings,
        "retain-update-1",
        retain_backup=True,
    )
    assert retry.backup_directory is None
    assert backup.is_dir()

    # The next retaining update takes the lowest free backup number.
    second = update_workspace_from_spec(
        target,
        after["workspaceRevision"],
        updated_spec,
        bindings,
        "retain-update-2",
        retain_backup=True,
    )
    assert second.backup_directory == tmp_path / ".workspace.replace-backup-2"
    assert second.backup_directory is not None
    retained_second = read_engineering_snapshot_from_directory(second.backup_directory)
    assert retained_second["workspaceRevision"] == after["workspaceRevision"]


def _assert_step_directories(target, legacy_names):
    """Each step has exactly one directory, indexed, whose unindexed name is *legacy_names*."""
    created = [path.name for path in target.iterdir() if path.is_dir()]
    for legacy in legacy_names:
        matches = [name for name in created if unindexed_step_directory(name) == legacy]
        assert len(matches) == 1 and matches[0] != legacy, (legacy, created)


def test_workspace_spec_create_and_update_materialize_step_directories(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings)

    expected_directories = [
        "synthesis_yosys",
        "pre_floorplan_ecc",
        "macro_placement_ecc",
        "post_floorplan_ecc",
        "placement_placeopt",
        "cts_placeopt",
        "routing_placeopt",
        "harden_ecc",
    ]
    _assert_step_directories(target, expected_directories)

    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["design"]["clockPort"] = "clock"
    update_workspace_from_spec(
        target,
        read_engineering_snapshot(created)["workspaceRevision"],
        updated_spec,
        bindings,
    )
    _assert_step_directories(target, expected_directories)


def test_workspace_spec_update_without_retain_backup_keeps_no_backup(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings, "create-1")
    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["design"]["clockPort"] = "clock"

    result = update_workspace_from_spec(
        target,
        read_engineering_snapshot(created)["workspaceRevision"],
        updated_spec,
        bindings,
        "default-update-1",
    )

    assert result.backup_directory is None
    assert _update_sidecars(tmp_path) == []


def test_workspace_spec_update_retain_backup_failure_keeps_original_tree(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.engine import (
        WorkspaceLifecycleError,
        create_workspace_from_spec,
        update_workspace_from_spec,
    )
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings, "create-1")
    before = read_engineering_snapshot(created)
    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["inputs"].append({"inputId": "rtl-extra", "role": "rtl"})

    with pytest.raises(WorkspaceLifecycleError) as failed:
        update_workspace_from_spec(
            target,
            before["workspaceRevision"],
            updated_spec,
            bindings,
            "retain-fail-1",
            retain_backup=True,
        )

    assert failed.value.code == "workspace_spec_invalid"
    assert read_engineering_snapshot(created) == before
    assert _update_sidecars(tmp_path) == []


def test_workspace_spec_update_retain_backup_rolls_back_when_reload_fails(
    tmp_path, minimal_ics55_pdk_factory, monkeypatch
):
    import chipcompiler.engine.workspace.lifecycle as lifecycle
    from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings, "create-1")
    before = read_engineering_snapshot(created)
    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["design"]["clockPort"] = "clock"

    original_load = lifecycle.read_committed_workspace
    loads = {"count": 0}

    def fail_post_exchange_load(path):
        if Path(path) == target:
            loads["count"] += 1
            if loads["count"] > 1:
                raise OSError("simulated post-exchange load failure")
        return original_load(path)

    monkeypatch.setattr(lifecycle, "read_committed_workspace", fail_post_exchange_load)

    with pytest.raises(OSError, match="simulated post-exchange load failure"):
        update_workspace_from_spec(
            target,
            before["workspaceRevision"],
            updated_spec,
            bindings,
            "retain-rollback-1",
            retain_backup=True,
        )

    # The rollback re-exchange restored the old tree; a failed update retains
    # no backup and leaves no staging residue.
    assert read_engineering_snapshot(created) == before
    assert _update_sidecars(tmp_path) == []


def test_workspace_spec_update_sweeps_stale_staging_siblings(tmp_path, minimal_ics55_pdk_factory):
    from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import (
        read_engineering_snapshot,
        read_engineering_snapshot_from_directory,
    )

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    created = create_workspace_from_spec(target, payload["workspaceSpec"], bindings, "create-1")
    before = read_engineering_snapshot(created)
    # Residue from a hard-killed earlier update: only staging siblings are
    # swept; retained backups and unrelated siblings stay untouched.
    stale = tmp_path / ".workspace.staging-crashed"
    (stale / "home").mkdir(parents=True)
    (stale / "home" / "params.toml").write_text("residue = true\n", encoding="utf-8")
    backup = tmp_path / ".workspace.replace-backup-3"
    backup.mkdir()
    unrelated = tmp_path / ".other.staging-crashed"
    unrelated.mkdir()
    updated_spec = deepcopy(payload["workspaceSpec"])
    updated_spec["design"]["clockPort"] = "clock"

    update_workspace_from_spec(
        target,
        before["workspaceRevision"],
        updated_spec,
        bindings,
        "sweep-update-1",
    )

    assert not stale.exists()
    assert backup.is_dir()
    assert unrelated.is_dir()
    # No staging tree of this workspace remains (lock files are not trees).
    assert _update_sidecars(tmp_path) == [".other.staging-crashed", ".workspace.replace-backup-3"]
    after = read_engineering_snapshot_from_directory(target)
    assert after["workspaceRevision"] == before["workspaceRevision"] + 1


def _update_sidecars(directory: Path) -> list[str]:
    """Staging/backup tree siblings left behind by an in-place update."""
    return sorted(
        path.name
        for path in directory.iterdir()
        if path.is_dir() and (".staging-" in path.name or ".replace-backup-" in path.name)
    )


def test_workspace_spec_stale_revision_does_not_create_missing_snapshot(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.engine import WorkspaceLifecycleError, create_workspace_from_spec

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    create_workspace_from_spec(target, payload["workspaceSpec"], bindings)
    snapshot = target / "home" / "engineering-snapshot.json"
    snapshot.unlink()

    with pytest.raises(WorkspaceLifecycleError) as conflict:
        from chipcompiler.engine import update_workspace_from_spec

        update_workspace_from_spec(
            target,
            2,
            payload["workspaceSpec"],
            bindings,
            "stale-update",
        )

    assert conflict.value.code == "revision_conflict"
    assert not snapshot.exists()


def test_workspace_spec_rejects_invalid_existing_snapshot(tmp_path, minimal_ics55_pdk_factory):
    from chipcompiler.engine import (
        WorkspaceLifecycleError,
        create_workspace_from_spec,
        update_workspace_from_spec,
    )

    payload, bindings = _shared_fixture("valid.json")
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = tmp_path / "workspace"
    create_workspace_from_spec(target, payload["workspaceSpec"], bindings)
    snapshot = target / "home" / "engineering-snapshot.json"
    snapshot.write_text('{"schemaVersion": 2}', encoding="utf-8")

    with pytest.raises(WorkspaceLifecycleError) as invalid:
        update_workspace_from_spec(
            target,
            1,
            payload["workspaceSpec"],
            bindings,
            "invalid-snapshot-update",
        )

    assert invalid.value.code == "workspace_invalid"
    assert snapshot.read_text(encoding="utf-8") == '{"schemaVersion": 2}'
