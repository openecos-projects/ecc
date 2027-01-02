"""Geometry has one writable mode across configuration layers, edits and rebuilds."""

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.flow.controls import project_flow_options
from chipcompiler.data.parameter_schema import (
    build_backend_overrides,
    lookup_schema,
    parse_cli_overrides,
    parse_toml_params,
    resolve_parameters,
)
from chipcompiler.data.workspace.parameters import (
    set_workspace_param,
    unset_workspace_param,
    workspace_param_diff,
    workspace_param_value,
)
from chipcompiler.engine.workspace.projection import build_workspace_configuration_projection
from chipcompiler.params.evidence import build_step_parameter_record
from chipcompiler.params.journal import carried_parameters

MODE = "geometry.mode"
ALIAS = "geometry.snapshot"


@pytest.mark.parametrize(
    "toml,workspace,cli,mode,source",
    [
        ({}, {}, {}, "eager", "default"),
        ({ALIAS: False}, {}, {}, "off", "ecc.toml"),
        ({MODE: "lazy"}, {ALIAS: True}, {}, "eager", "workspace"),
        ({ALIAS: False}, {MODE: "lazy"}, {}, "lazy", "workspace"),
        ({ALIAS: False}, {MODE: "lazy"}, {ALIAS: True}, "eager", "cli"),
        ({MODE: "eager"}, {ALIAS: False}, {MODE: "lazy"}, "lazy", "cli"),
        ({MODE: "lazy"}, {}, {ALIAS: False}, "off", "cli"),
    ],
)
def test_geometry_layer_precedence(toml, workspace, cli, mode, source):
    resolved, errors = resolve_parameters(toml, cli, workspace_overrides=workspace)
    assert not errors
    assert {r.param: (r.value, r.source) for r in resolved if r.param in (MODE, ALIAS)} == {
        MODE: (mode, source),
        ALIAS: (mode != "off", source),
    }
    assert build_backend_overrides(resolved, include_defaults=True)["geometry"] == {
        "mode": mode,
        "clock_tree": True,
    }


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("mode", ["eager", "lazy", "off"])
def test_alias_agreement_per_layer(mode, snapshot):
    layer = {MODE: mode, ALIAS: snapshot}
    results = [
        parse_toml_params({"geometry": {"snapshot": snapshot, "mode": mode}}),
        parse_cli_overrides([f"{MODE}={mode}", f"{ALIAS}={snapshot}"]),
    ]
    if (mode, snapshot) in [("eager", True), ("off", False)]:
        assert results == [({MODE: mode}, [])] * 2
    else:
        for values, errors in results:
            assert not values and "geometry.mode and geometry.snapshot" in errors[0]
        with pytest.raises(ValueError, match="geometry.mode and geometry.snapshot"):
            resolve_parameters(toml_overrides=layer, cli_overrides={MODE: "lazy"})


@pytest.mark.parametrize("unset", [MODE, ALIAS])
def test_legacy_workspace_projection_and_journal_migration(tmp_path, unset):
    workspace = Workspace(directory=tmp_path)
    data = workspace.parameters.data
    data.update(
        {
            "geometry": {"snapshot": False, "clock_tree": True},
            "_param_sources": {ALIAS: "ecc.toml"},
            "workspace_param_overrides": [{"key": ALIAS, "baseline": True, "value": False}],
        }
    )
    projection = build_workspace_configuration_projection(workspace)["workspaceSpec"]["parameters"]
    assert (projection[MODE], projection[ALIAS]) == ("off", False)
    project_flow_options(workspace)
    assert workspace.flow.data.get("options") == {
        "geometry": {"mode": "off", "snapshot": False, "clock_tree": False},
        "replay": {"enabled": False},
    }
    evidence = build_step_parameter_record(workspace, "synthesis", "yosys")
    assert next(row for row in evidence["parameters"] if row["param"] == MODE) == {
        "param": MODE,
        "value": "off",
        "default": "eager",
        "source": "workspace",
    }
    journal = [{"key": MODE, "baseline": "eager", "value": "off"}]
    assert workspace_param_diff(workspace) == journal
    assert carried_parameters(data) == {
        "geometry": {"mode": "off"},
        "_param_sources": {MODE: "ecc.toml"},
        "workspace_param_overrides": journal,
    }
    assert set_workspace_param(workspace, lookup_schema(MODE), "lazy") == ("eager", None)
    assert workspace_param_value(workspace, lookup_schema(ALIAS)) is True
    assert data["geometry"] == {"mode": "lazy", "clock_tree": True}
    assert data["workspace_param_overrides"] == [journal[0] | {"value": "lazy"}]
    assert unset_workspace_param(workspace, lookup_schema(unset)) == ("eager", None)
    assert data["geometry"] == {"mode": "eager", "clock_tree": True}
    assert workspace_param_diff(workspace) == []
