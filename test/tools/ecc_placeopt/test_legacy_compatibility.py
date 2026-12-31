import json
import re

import pytest

from chipcompiler.data.flow.catalog import build_default_flow_catalog, resolve_flow_plan
from chipcompiler.data.flow.plan import plan_flow, preset_chain
from chipcompiler.data.flow.selection import (
    build_flow_range,
    resolve_insert_steps,
    resolve_skip_steps,
)
from chipcompiler.data.types import (
    FLOW_STEP_POLICIES,
    PlacementLegality,
    StepEnum,
    ToolName,
    retired_step_migration_hint,
)
from chipcompiler.data.workspace.models import Flow, Workspace, WorkspaceStep
from chipcompiler.engine.flow.runner import EngineFlow

RETIRED = {
    "preplace": "placement",
    "diff_opt": "placement",
    "diff_sizing": "placement",
    "legalization": "cts",
    "timing_optimization": "routing",
}
ACTIVE = (
    "synthesis",
    "pre_floorplan",
    "macro_placement",
    "post_floorplan",
    "placement",
    "cts",
    "routing",
    "filler",
    "lvs",
    "drc",
    "antenna_check",
    "post_route_lec",
    "rcx",
    "sta",
    "power_analysis",
    "emir",
    "harden",
)


def test_historical_ledger_can_be_inspected_without_modifying_workspace(tmp_path):
    path = tmp_path / "home/flow.json"
    path.parent.mkdir()
    steps = []
    for name in RETIRED:
        tool = "sizer" if name in {"preplace", "timing_optimization"} else "dreamplace"
        for step, provider in ((name, tool), (f"lec@{name}", "kepler_formal")):
            steps.append(
                {
                    "name": step,
                    "directory": f"{len(steps):02}_{step}",
                    "tool": provider,
                    "state": "Success",
                    "category": "PNR" if step == name else "CHECKER",
                }
            )
    raw = json.dumps({"schema_version": 3, "steps": steps})
    path.write_text(raw)
    ledger = Flow(path=path, read_only=True)
    engine = EngineFlow(Workspace(directory=tmp_path, flow=ledger))
    assert ledger.steps() == steps
    preplace_hint = retired_step_migration_hint("preplace")
    assert preplace_hint is not None
    with pytest.raises(ValueError, match=re.escape(preplace_hint)):
        engine.run_steps()
    assert path.read_text() == raw
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("name", RETIRED)
def test_retired_boundaries_and_skips_explain_migration(name):
    hint = retired_step_migration_hint(name)
    assert hint is not None
    assert name in hint and RETIRED[name] in hint
    with pytest.raises(ValueError, match=re.escape(hint)):
        resolve_skip_steps({"skip_steps": [name]})
    with pytest.raises(ValueError, match=re.escape(hint)):
        build_flow_range(name, "routing")
    with pytest.raises(ValueError, match=re.escape(hint)):
        build_flow_range("synthesis", name)


@pytest.mark.parametrize(("name", "replacement"), RETIRED.items())
def test_retired_lec_anchor_suggests_an_insertable_replacement(name, replacement):
    with pytest.raises(ValueError, match="retired") as exc:
        resolve_insert_steps({"insert_steps": [f"lec@{name}"]})
    suggestion = f"lec@{replacement}"
    assert name in str(exc.value) and suggestion in str(exc.value)
    assert resolve_insert_steps({"insert_steps": [suggestion]}) == (suggestion,)


@pytest.mark.parametrize("name", RETIRED)
@pytest.mark.parametrize("prefix", ["", "lec@"])
def test_engine_refuses_retired_execution_before_dispatch(tmp_path, name, prefix):
    engine = EngineFlow(Workspace(directory=tmp_path))
    step = WorkspaceStep(name=prefix + name, tool="kepler_formal" if prefix else "dreamplace")
    hint = retired_step_migration_hint(name)
    assert hint is not None
    with pytest.raises(ValueError, match=re.escape(hint)):
        engine.run_step(step)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("tool", ["sizer", "dreamplace"])
def test_active_name_cannot_execute_through_retired_tool(tmp_path, tool):
    engine = EngineFlow(Workspace(directory=tmp_path))
    with pytest.raises(ValueError, match=f"{tool}.*read-only.*PlaceOpt"):
        engine.run_step(WorkspaceStep(name="placement", tool=tool))


def test_active_flow_matches_runtime_catalog_and_placeopt_ownership():
    chain = preset_chain("rtl2gds")
    plan = resolve_flow_plan(
        build_default_flow_catalog(), enable_optional={"post_route_lec"}, validate_providers=True
    )
    assert plan.step_order == tuple(name for name, _ in chain) == ACTIVE
    assert plan.step_providers == dict(chain)
    assert {name for name, tool in chain if tool == ToolName.PLACEOPT} == {
        "placement",
        "cts",
        "routing",
    }
    assert FLOW_STEP_POLICIES[StepEnum.CTS].legality == PlacementLegality.LEGALIZED


@pytest.mark.parametrize(
    ("flow", "materials"), [({"no_clock": True}, {"clock_port": "clk"}), ({}, {"clock_port": " "})]
)
def test_no_clock_keeps_routing_and_downstream_steps(flow, materials):
    skip = resolve_skip_steps(flow, materials=materials)
    selection = plan_flow(preset_chain("rtl2gds"), skip_steps=skip)
    assert selection.errors == ()
    runtime = resolve_flow_plan(
        build_default_flow_catalog(),
        skip_steps=set(skip),
        enable_optional={"post_route_lec"},
        validate_providers=True,
    )
    assert runtime.step_order == selection.enabled_steps == tuple(s for s in ACTIVE if s != "cts")
    assert "routing" in runtime.required_steps
    assert runtime.step_providers["routing"] == ToolName.PLACEOPT
