"""PlaceOpt model constraints apply to the complete edit, independent of key order."""

import json

import pytest

from chipcompiler.analysis.quality.parameters import inspect_parameters
from chipcompiler.data.workspace.paths import workspace_config_paths

MODE = "timing_opt.hold_rc_mode"
ROUTE = "timing_opt.global_routing_rc"
WIRE = "timing_opt.placement_wire_"
R = WIRE + "resistance_ohm_per_um"
C = WIRE + "capacitance_pf_per_um"
CORNER = WIRE + "rc_corner"
PAIR = {"corner": "min", "resistance_ohm_per_um": 0.15, "capacitance_pf_per_um": 0.23}
MODEL = {
    "corner": "min",
    "layers": {"M1": {"resistance_ohm_per_um": 1.0, "capacitance_pf_per_um": 0.3}},
    "vias": {},
}


def _workspace(create, mode, *, pair=PAIR, model=MODEL):
    explicit = {MODE: mode, ROUTE: model}
    hold = {"rc_mode": mode, "global_routing_rc": model}
    if pair is not None:
        hold["placement_wire_rc"] = pair
        explicit.update(
            {
                key: pair[field]
                for key, field in (
                    (R, "resistance_ohm_per_um"),
                    (C, "capacitance_pf_per_um"),
                    (CORNER, "corner"),
                )
                if field in pair
            }
        )
    ws = create(explicit=explicit)
    path = workspace_config_paths(ws.path)["optimization"]
    path.write_text(json.dumps({"hold_stage": hold}))
    return ws


@pytest.mark.parametrize(("key", "value"), [(R, 0.4), (C, 0.12), (CORNER, "other")])
def test_rc_coefficients_cannot_be_tuned_in_another_mode(parameter_workspace, key, value):
    ws = _workspace(parameter_workspace, "global_routing")
    settings, report = inspect_parameters(ws, [f"{key}={value}"])
    assert settings.checker is not None
    preview = report["preview"]
    assert not preview["valid"] and not preview["affected"] and not preview["invalidated"]
    assert preview["errors"] == [{"key": key, "code": "parameter_not_applicable"}]
    assert not settings.checker(key, value)
    assert ws.unchanged()


@pytest.mark.parametrize("mode_first", [True, False])
def test_switch_and_wire_changes_are_atomic_but_not_tuning_knobs(parameter_workspace, mode_first):
    ws = _workspace(parameter_workspace, "global_routing")
    batch = [f"{MODE}=placement", f"{R}=0.3", f"{C}=0.5"]
    settings, report = inspect_parameters(ws, batch if mode_first else batch[::-1])
    assert settings.checker is not None
    assert report["preview"]["valid"]
    assert settings.checker(MODE, "placement")
    assert not settings.checker(R, 0.3)
    assert not settings.checker(C, 0.5)
    assert ws.unchanged()


@pytest.mark.parametrize(
    ("pair", "ok"),
    [
        (None, True),
        (PAIR, True),
        ({**PAIR, "resistance_ohm_per_um": 0}, False),
        ({**PAIR, "capacitance_pf_per_um": 0}, False),
        ({**PAIR, "corner": ""}, False),
        ({"resistance_ohm_per_um": 0.1}, False),
    ],
)
def test_optional_placement_pair_must_be_complete_if_supplied(parameter_workspace, pair, ok):
    ws = _workspace(parameter_workspace, "global_routing", pair=pair)
    settings, report = inspect_parameters(ws, [f"{MODE}=placement"])
    assert settings.checker is not None
    assert report["preview"]["valid"] is ok
    assert settings.checker(MODE, "placement") is ok
    assert ws.unchanged()


def test_global_routing_switch_needs_matching_layer_data(parameter_workspace):
    ws = _workspace(parameter_workspace, "placement", model={})
    settings, report = inspect_parameters(ws, [f"{MODE}=global_routing"])
    assert settings.checker is not None
    assert report["preview"]["errors"] == [{"key": MODE, "code": "invalid_parameter"}]
    assert not settings.checker(MODE, "global_routing")
    patch = f"{ROUTE}={json.dumps(MODEL)}"
    assert not inspect_parameters(ws, [patch])[1]["preview"]["valid"]
    settings, report = inspect_parameters(ws, [patch, f"{MODE}=global_routing"])
    assert settings.checker is not None
    assert report["preview"]["valid"]
    assert not settings.checker(MODE, "global_routing")
    assert ws.unchanged()


def test_global_patch_rejects_invalid_effective_rc(parameter_workspace):
    ws = _workspace(parameter_workspace, "global_routing")
    bad = {"layers": {"M1": {"capacitance_pf_per_um": -1}}}
    result = inspect_parameters(ws, [f"{ROUTE}={json.dumps(bad)}"])[1]["preview"]
    assert not result["valid"] and result["errors"][0]["code"] == "invalid_parameter"
    assert ws.unchanged()
