import json
from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.data import POST_HARDEN_STEPS
from chipcompiler.engine.workspace.configuration import build_workspace_configuration_projection
from chipcompiler.engine.workspace.spec import describe_workspace_spec, validate_workspace_spec

FIXTURES = Path(__file__).parents[1] / "fixtures" / "workspace_spec"


def _valid_fixture() -> tuple[dict, dict]:
    payload = json.loads((FIXTURES / "valid.json").read_text(encoding="utf-8"))
    bindings = deepcopy(payload["workspaceBindings"])
    bindings["inputs"] = {key: str(FIXTURES / value) for key, value in bindings["inputs"].items()}
    bindings["pdk"]["root"] = str(FIXTURES / bindings["pdk"]["root"])
    return deepcopy(payload["workspaceSpec"]), bindings


def _issue_codes(spec: dict, bindings: dict) -> set[str]:
    return {issue["code"] for issue in validate_workspace_spec(spec, bindings)["issues"]}


def test_discovery_lists_the_klayout_signoff_steps_for_rtl2gds_only():
    flows = {flow["flowId"]: flow for flow in describe_workspace_spec()["flowDefinitions"]}

    assert flows["rtl2gds"]["klayoutSignoffStepIds"] == list(POST_HARDEN_STEPS)
    assert flows["syn_sta"]["klayoutSignoffStepIds"] == []
    assert not set(POST_HARDEN_STEPS) & set(flows["rtl2gds"]["stepIds"])


def test_klayout_signoff_admits_post_harden_flow_boundaries(tmp_path, minimal_ics55_pdk_factory):
    spec, bindings = _valid_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    flow: dict[str, object] = {
        "flowId": "rtl2gds",
        "fromStepId": "harden",
        "throughStepId": "gds_lvs",
    }
    assert "unknown_flow_boundary" in _issue_codes(spec | {"flow": flow}, bindings)
    assert _issue_codes(spec | {"flow": flow | {"klayoutSignoff": True}}, bindings) == set()


@pytest.mark.parametrize(
    ("flow", "code"),
    [
        ({"flowId": "rtl2gds", "klayoutSignoff": "true"}, "invalid_type"),
        ({"flowId": "syn_sta", "klayoutSignoff": True}, "klayout_signoff_requires_rtl2gds"),
    ],
)
def test_klayout_signoff_rejects_invalid_values(flow, code):
    spec, bindings = _valid_fixture()
    spec["flow"] = flow
    assert code in _issue_codes(spec, bindings)


def test_klayout_signoff_workspace_round_trips_through_its_snapshot(
    tmp_path, minimal_ics55_pdk_factory
):
    from chipcompiler.engine import create_workspace_from_spec

    spec, bindings = _valid_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    spec["flow"] = {
        "flowId": "rtl2gds",
        "fromStepId": "harden",
        "throughStepId": "gds_lvs",
        "klayoutSignoff": True,
    }
    workspace = create_workspace_from_spec(tmp_path / "workspace", spec, bindings)

    flow = build_workspace_configuration_projection(workspace)["workspaceSpec"]["flow"]
    assert flow == {
        "flowId": "rtl2gds",
        "klayoutSignoff": True,
        "fromStepId": "harden",
        "throughStepId": "gds_lvs",
    }
    assert _issue_codes(spec | {"flow": flow}, bindings) == set()
