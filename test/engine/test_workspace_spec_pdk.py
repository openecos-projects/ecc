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
