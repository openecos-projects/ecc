"""No paths, partial process fingerprints or reads outside the bound release."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.comparison.provenance import digest
from chipcompiler.data.pdk import PDK_ICS55
from chipcompiler.data.pdk.profiles import project_sta
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.engine.identity import process as identity


def _checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def workspace(tmp_path, minimal_ics55_pdk_factory, monkeypatch):
    root = minimal_ics55_pdk_factory(tmp_path / "release")
    monkeypatch.setenv("ECC_PDK_ROOT", str(root))
    pdk = PDK_ICS55(root)
    ws = Workspace(directory=tmp_path / "run", pdk=pdk)
    ws.config = workspace_config_paths(ws.directory)
    ws.config["dir"].mkdir(parents=True)
    db = {
        "tech_lef_path": str(pdk.tech),
        "lef_paths": list(map(str, pdk.lefs)),
        "lib_path": list(map(str, pdk.libs)),
    }
    ws.config["db"].write_text(json.dumps({"INPUT": db}))
    sta = project_sta(pdk, {})
    releases = {}
    for group in sta["liberty"]:
        paths = [root / path.lstrip("/") for path in group["path"]]
        for path in paths:
            path.write_text(path.name)
            releases[path.relative_to(root).as_posix()] = _checksum(path)
        group["path"] = list(map(str, paths))
    ws.config["sta"].write_text(json.dumps(sta))
    manifest = root / "sha256/release-files.sha256"
    manifest.parent.mkdir()
    manifest.write_text("".join(f"{value}  {file}\n" for file, value in releases.items()))
    return ws


def test_identity_is_portable_ordered_and_read_only(workspace, tmp_path, monkeypatch):
    root = workspace.pdk.root
    sta = json.loads(workspace.config["sta"].read_bytes())

    def contents():
        return {p: _checksum(p) for p in tmp_path.rglob("*") if p.is_file()}

    before = contents()
    reads = []
    original = identity.ArtifactTree.digest

    def observe(self, path, *, limit):
        reads.append(path)
        return original(self, path, limit=limit)

    monkeypatch.setattr(identity.ArtifactTree, "digest", observe)
    proof = identity.process_identities(workspace)
    assert contents() == before
    assert len(reads) == len(set(reads))  # Shared synthesis/STA files read once.
    assert str(root) not in json.dumps(proof)
    assert ".lib" not in json.dumps(proof)
    assert proof["pdk_marker_sha256"] == _checksum(root / "VERSION")
    assert proof["pdk_sha256"] != proof["pdk_marker_sha256"]
    assert proof["libraries"] == [
        {
            "corner": g["corner"],
            "temperature": g["temperature"],
            "paths_sha256": digest([Path(p).relative_to(root).as_posix() for p in g["path"]]),
            "sha256": [_checksum(Path(p)) for p in g["path"]],
        }
        for g in sta["liberty"]
    ]
    sta["liberty"][0]["path"].reverse()
    workspace.config["sta"].write_text(json.dumps(sta))
    other = identity.process_identities(workspace)
    assert other["pdk_sha256"] == proof["pdk_sha256"]
    assert other["libraries"][0]["sha256"] == proof["libraries"][0]["sha256"][::-1]
    assert other["libraries"][0]["paths_sha256"] != proof["libraries"][0]["paths_sha256"]


@pytest.mark.parametrize("view", ["tech", "lef"])
def test_same_marker_different_physical_view_changes_process(workspace, view):
    original = identity.process_identities(workspace)
    file = workspace.pdk.tech if view == "tech" else workspace.pdk.lefs[0]
    file.write_bytes(b"different process")
    actual = identity.process_identities(workspace)
    assert original["pdk_sha256"] != actual["pdk_sha256"]
    assert original["pdk_marker_sha256"] == actual["pdk_marker_sha256"]


@pytest.mark.parametrize("bad", ["missing", "untrusted", "manual", "overrides"])
def test_declarations_cannot_authorize_a_pdk_root(workspace, monkeypatch, bad):
    monkeypatch.delenv("CHIPCOMPILER_ICS55_PDK_ROOT", raising=False)
    if bad == "missing":
        monkeypatch.delenv("ECC_PDK_ROOT")
    elif bad == "untrusted":
        monkeypatch.setenv("ECC_PDK_ROOT", str(workspace.directory))
    elif bad == "manual":
        workspace.parameters.data["pdk_config"] = "elsewhere"
    else:
        workspace.parameters.data["pdk_overrides"] = {"libs": ["other.lib"]}
    monkeypatch.setattr(identity._Inputs, "metadata", lambda *_: pytest.fail("unexpected read"))
    assert identity.process_identities(workspace) == {}


@pytest.mark.parametrize("where", ["external", "unlisted", "config", "db", "rc_corner", "min_path"])
def test_only_standard_declared_views_can_be_measured(workspace, tmp_path, monkeypatch, where):
    other = tmp_path / "foreign.lib"
    other.write_text("external")
    config = workspace.config
    if where == "config":
        config["sta"] = other
    elif where == "db":
        workspace.pdk.tech = other
        db = json.loads(config["db"].read_bytes())
        db["INPUT"]["tech_lef_path"] = str(other)
        config["db"].write_text(json.dumps(db))
    else:
        sta = json.loads(config["sta"].read_bytes())
        group = sta["liberty"][0]
        if where == "unlisted":
            group["path"][0] = str(workspace.pdk.root / "private.lib")
        elif where == "external":
            group["path"][0] = str(other)
        else:
            group[where] = "Cworst" if where == "rc_corner" else [str(other)]
        config["sta"].write_text(json.dumps(sta))
    monkeypatch.setattr(identity._Inputs, "checksum", lambda *_: pytest.fail("unexpected read"))
    assert identity.process_identities(workspace) == {}


@pytest.mark.parametrize("bad", ["symlink", "parent", "hardlink", "fifo", "wrong", "missing"])
def test_release_checksums_require_verified_regular_models(workspace, tmp_path, bad):
    model = workspace.pdk.libs[0]
    copy = tmp_path / "outside"
    if bad == "parent":
        model.parent.rename(copy)
        model.parent.symlink_to(copy, target_is_directory=True)
    else:
        model.rename(copy)
        if bad == "symlink":
            model.symlink_to(copy)
        elif bad == "hardlink":
            model.hardlink_to(copy)
        elif bad == "fifo":
            os.mkfifo(model)
        elif bad == "wrong":
            model.write_text("tampered")
    assert identity.process_identities(workspace) == {}


def test_racing_edit_invalidates_the_whole_observation(workspace, monkeypatch):
    original = identity._Inputs.checksum

    def change(self, path):
        value = original(self, path)
        workspace.config["sta"].write_text("{}")
        return value

    monkeypatch.setattr(identity._Inputs, "checksum", change)
    assert identity.process_identities(workspace) == {}


def test_aggregate_io_budget_is_enforced(workspace, monkeypatch):
    monkeypatch.setattr(identity, "_INPUT_LIMIT", 1)
    assert identity.process_identities(workspace) == {}


@pytest.mark.parametrize("failure", ["marker", "duplicate", "conflicting", "malformed"])
def test_fail_closed_on_invalid_release_metadata(workspace, failure):
    root = workspace.pdk.root
    manifest = root / "sha256/release-files.sha256"
    if failure == "marker":
        (root / "VERSION").write_text("unrelated")
    elif failure == "duplicate":
        manifest.write_bytes(manifest.read_bytes() * 2)
    elif failure == "conflicting":
        (root / manifest.name).write_bytes(manifest.read_bytes())
    else:
        manifest.write_bytes(b"x")
    assert identity.process_identities(workspace) == {}


@pytest.mark.parametrize("condition", ["extra_corner", "unused", "empty_scenario", "duplicate"])
def test_unverifiable_activated_model_set_yields_no_receipt(workspace, condition):
    path = workspace.config["sta"]
    config = json.loads(path.read_bytes())
    if condition == "duplicate":
        path.write_text('{"liberty":[],' + json.dumps(config)[1:])
    else:
        if condition == "extra_corner":
            config["signoff"].append({"other": ["rc"]})
        elif condition == "unused":
            config["signoff"] = []
        else:
            key = next(iter(config["signoff"][0]))
            config["signoff"][0][key] = []
        path.write_text(json.dumps(config))
    assert identity.process_identities(workspace) == {}


def test_legacy_release_layout_and_secondary_root_binding(workspace, monkeypatch):
    root = workspace.pdk.root
    proof = identity.process_identities(workspace)
    assert proof
    monkeypatch.delenv("ECC_PDK_ROOT")
    monkeypatch.setenv("CHIPCOMPILER_ICS55_PDK_ROOT", str(root))
    (root / "sha256/release-files.sha256").rename(root / "release-files.sha256")
    assert identity.process_identities(workspace) == proof
