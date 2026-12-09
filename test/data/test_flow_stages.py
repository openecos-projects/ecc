"""Stages group the enabled steps the way the engine runs them; needs name each step's producers."""

import pytest

from chipcompiler.data import DEFAULT_SKIP_STEPS
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.needs import plan_needs
from chipcompiler.data.flow.plan import plan_flow, preset_chain
from chipcompiler.data.flow.policy import analysis_wave_end
from chipcompiler.data.flow.stages import StepStage, plan_stages
from chipcompiler.rtl2gds import resolve_skip_steps

_RTL2GDS = preset_chain("rtl2gds")


def _plan(skip=DEFAULT_SKIP_STEPS):
    return plan_flow(_RTL2GDS, skip_steps=skip).steps


def _by_name(steps, values):
    return {step.name: value for step, value in zip(steps, values, strict=True)}


def test_the_post_filler_checkers_form_parallel_stages():
    steps = _plan()
    stages = _by_name(steps, plan_stages(steps))

    assert stages["filler"] == StepStage(12, "", ())
    assert stages["lvs"] == StepStage(13, "a", ("drc", "antenna_check", "post_route_lec", "rcx"))
    assert stages["rcx"] == StepStage(13, "e", ("lvs", "drc", "antenna_check", "post_route_lec"))
    assert stages["sta"] == StepStage(14, "a", ("power_analysis",))
    assert stages["power_analysis"] == StepStage(14, "b", ("sta",))
    assert stages["emir"] == StepStage(15, "", ())
    assert stages["harden"] == StepStage(16, "", ())


def test_a_disabled_step_has_no_stage_and_the_stages_after_it_renumber():
    steps = _plan(skip=[*DEFAULT_SKIP_STEPS, "drc"])
    stages = _by_name(steps, plan_stages(steps))

    assert stages["drc"] == StepStage(None, "", ())
    assert stages["drc"].label == ""
    assert stages["lvs"] == StepStage(13, "a", ("antenna_check", "post_route_lec", "rcx"))
    assert stages["harden"] == StepStage(16, "", ())


def _waves(names, stages):
    """Names grouped by stage number, in order; a disabled step (no stage) is left out."""
    groups: dict[int, list[str]] = {}
    for name, stage in zip(names, stages, strict=True):
        if stage.stage is not None:
            groups.setdefault(stage.stage, []).append(name)
    return list(groups.values())


def _ledger_waves(flow_config):
    """The analysis waves the engine finds in the ledger a fresh run builds."""
    records = build_dynamic_flow_data(flow_config).get("steps", [])
    waves, start = [], 0
    while start < len(records):
        end = analysis_wave_end(records, start)
        waves.append([record["name"] for record in records[start:end]])
        start = end
    return waves


_CHAIN_NAMES = [name for name, _tool in _RTL2GDS]
_SYNTHESIS_TO_FILLER = _CHAIN_NAMES[
    _CHAIN_NAMES.index("synthesis") : _CHAIN_NAMES.index("filler") + 1
]


@pytest.mark.parametrize(
    "flow_config",
    [
        pytest.param({"preset": "rtl2gds"}, id="default-skip"),
        pytest.param({"preset": "rtl2gds", "skip_steps": []}, id="nothing-skipped"),
        pytest.param(
            {"preset": "rtl2gds", "skip_steps": [*DEFAULT_SKIP_STEPS, "drc"]}, id="drc-disabled"
        ),
        pytest.param(
            {"preset": "rtl2gds", "skip_steps": _SYNTHESIS_TO_FILLER}, id="synthesis-to-filler"
        ),
        pytest.param(
            {"start_step": "synthesis", "end_step": "post_route_lec"}, id="range-to-post_route_lec"
        ),
        pytest.param(
            {"start_step": "routing", "end_step": "rcx", "skip_steps": []}, id="route-RCX"
        ),
        pytest.param({"preset": "syn_sta"}, id="syn_sta"),
        pytest.param({"preset": "synthesis_lec", "skip_steps": []}, id="synthesis_lec"),
        pytest.param({"preset": "routability_pnr"}, id="routability_pnr"),
    ],
)
def test_the_stages_are_the_analysis_waves_of_the_ledger_a_fresh_run_builds(flow_config):
    preset = flow_config.get("preset", "rtl2gds")
    plan = plan_flow(
        preset_chain(preset),
        skip_steps=resolve_skip_steps(flow_config),
        start=flow_config.get("start_step"),
        end=flow_config.get("end_step"),
    )
    names = [step.name for step in plan.steps]

    assert _waves(names, plan_stages(plan.steps)) == _ledger_waves(flow_config)


def test_after_keeps_a_producer_unless_another_producer_relays_all_it_gives():
    steps = _plan()
    needs = _by_name(steps, plan_needs(steps))

    assert {
        name: needs[name].after
        for name in (
            "routing",
            "lvs",
            "post_route_lec",
            "rcx",
            "sta",
            "power_analysis",
            "emir",
            "harden",
        )
    } == {
        "routing": ("timing_optimization", "cts"),
        "lvs": ("filler",),
        "post_route_lec": ("filler", "synthesis"),
        "rcx": ("filler",),
        # RCX relays filled from filler, but nothing else relays CTS's clock tree.
        "sta": ("rcx", "cts"),
        "power_analysis": ("rcx", "cts"),
        "emir": ("power_analysis", "post_floorplan"),
        "harden": ("rcx", "cts"),
    }


def test_a_capability_nothing_provides_has_no_producer():
    steps = _plan()
    needs = _by_name(steps, plan_needs(steps))

    assert needs["synthesis"].producers == (("rtl", None),)
    assert needs["synthesis"].after == ()


def test_producers_are_the_enabled_steps_only():
    steps = _plan(skip=[*DEFAULT_SKIP_STEPS, "cts"])
    needs = _by_name(steps, plan_needs(steps))

    assert dict(needs["routing"].producers)["clock_tree"] is None
    assert needs["routing"].after == ("timing_optimization",)
