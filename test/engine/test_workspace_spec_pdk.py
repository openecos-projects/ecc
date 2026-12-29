"""Workspace release pins must be consistent with the installed ICS55 data."""

import json
from pathlib import Path

import pytest

from chipcompiler.engine.workspace.spec import validate_workspace_spec


@pytest.fixture
def workspace(tmp_path, minimal_ics55_pdk_factory):
    fixtures = Path(__file__).parents[1] / "fixtures" / "workspace_spec"
    payload = json.loads((fixtures / "valid.json").read_text(encoding="utf-8"))
    bindings = payload["workspaceBindings"]
    bindings["inputs"] = {key: str(fixtures / path) for key, path in bindings["inputs"].items()}
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    return payload["workspaceSpec"], bindings


@pytest.mark.parametrize("version", ["v2", "ics55-v2", "2.0.0", "v2-2026.10.28", "a" * 40])
def test_workspace_preserves_matching_ics55_release_pin(workspace, version):
    spec, bindings = workspace
    spec["pdk"]["version"] = bindings["pdk"]["version"] = version

    result = validate_workspace_spec(spec, bindings)

    assert result["issues"] == []
    assert result["resolvedWorkspaceSpec"]["pdk"]["version"] == version


@pytest.mark.parametrize(
    ("request_version", "bound_version", "path"),
    [
        ("v3", "v3", "/pdk/version"),
        (None, "unknown", "/bindings/pdk/version"),
        ("2.0.0", "2.0.1", "/bindings/pdk/version"),
    ],
)
def test_workspace_rejects_incompatible_ics55_versions(
    workspace, request_version, bound_version, path
):
    spec, bindings = workspace
    spec["pdk"]["version"] = request_version
    bindings["pdk"]["version"] = bound_version

    result = validate_workspace_spec(spec, bindings)

    assert [(issue["code"], issue["path"]) for issue in result["issues"]] == [
        ("pdk_binding_mismatch", path)
    ]
    assert "resolvedWorkspaceSpec" not in result


def test_workspace_release_pin_cannot_override_incompatible_marker(workspace):
    spec, bindings = workspace
    spec["pdk"]["version"] = bindings["pdk"]["version"] = "a" * 40
    Path(bindings["pdk"]["root"], "VERSION").write_text("unknown-pdk")

    result = validate_workspace_spec(spec, bindings)

    assert result["issues"][0]["path"] == "/bindings/pdk/root"
    assert result["issues"][0]["details"]["expected"] == "ics55-v2"
    assert "resolvedWorkspaceSpec" not in result


@pytest.mark.parametrize("marked", [False, True])
def test_workspace_requires_the_default_cell_views(workspace, tmp_path, marked):
    spec, bindings = workspace
    root = tmp_path / "empty"
    root.mkdir()
    if marked:
        (root / "VERSION").write_text("ics55-v2\n")
    bindings["pdk"]["root"] = str(root)

    result = validate_workspace_spec(spec, bindings)

    assert "resolvedWorkspaceSpec" not in result
    assert [(item["code"], item["path"]) for item in result["issues"]] == [
        ("pdk_binding_mismatch", "/bindings/pdk/root")
    ]


def test_workspace_checks_manual_cell_paths_before_hashing(workspace):
    from chipcompiler.data.pdk import PDK_ICS55

    spec, bindings = workspace
    pdk = PDK_ICS55(bindings["pdk"]["root"])
    views = {"tech": pdk.tech, "lef": pdk.lefs[0], "liberty": pdk.libs[0]}
    spec["pdk"]["mode"] = "manual"
    spec["pdk"]["files"] = [{"fileId": role, "role": role} for role in views]
    files = {role: str(path) for role, path in views.items()}
    bindings["pdk"]["files"] = files
    assert validate_workspace_spec(spec, bindings)["issues"] == []

    incompatible = Path(bindings["pdk"]["root"]) / "IP/STD_cell/other-process/liberty/std.lib"
    incompatible.parent.mkdir(parents=True)
    incompatible.touch()
    files["liberty"] = str(incompatible)

    result = validate_workspace_spec(spec, bindings)
    assert result["issues"][0]["code"] == "pdk_binding_mismatch"
    assert "9T" in result["issues"][0]["details"]["reason"]
    assert "resolvedWorkspaceSpec" not in result


def test_rebinding_checks_the_declared_release_before_mutation(workspace, tmp_path):
    from chipcompiler.engine.workspace.lifecycle import (
        WorkspaceLifecycleError,
        apply_workspace_bindings,
        assess_execution_readiness,
        create_workspace_from_spec,
    )

    spec, bindings = workspace
    target = tmp_path / "work"
    created = create_workspace_from_spec(target, spec, bindings)
    original = created.pdk
    bindings["pdk"]["version"] = "v3"
    assert assess_execution_readiness(target, bindings) == {
        "ready": False,
        "code": "pdk_binding_mismatch",
    }
    with pytest.raises(WorkspaceLifecycleError, match="9T"):
        apply_workspace_bindings(created, bindings)
    assert created.pdk is original

    bindings["pdk"]["version"] = "v2-2026.10.28"
    assert assess_execution_readiness(target, bindings) == {"ready": True}


def test_reopening_checks_the_persisted_database_views(workspace, tmp_path):
    from chipcompiler.data.workspace.read import read_workspace
    from chipcompiler.engine.workspace.lifecycle import create_workspace_from_spec

    spec, bindings = workspace
    target = tmp_path / "work"
    created = create_workspace_from_spec(target, spec, bindings)
    path = created.config["db"]
    db = json.loads(path.read_text())
    db["INPUT"]["lef_paths"] = ["/IP/STD_cell/unmatched/lef/std.lef"]
    path.write_text(json.dumps(db))

    with pytest.raises(ValueError, match="9T"):
        read_workspace(target, read_only=False)
