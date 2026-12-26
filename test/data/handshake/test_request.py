"""A step rebuilt from its req.json matches the step the flow wired."""

from pathlib import Path

import pytest

from chipcompiler.data import EccOutput, OriginDesign, StateEnum, StepEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepResponse,
    UpstreamResponse,
    build_step_request,
    missing_design_data,
    write_response,
)
from chipcompiler.data.types import AnalysisData, DesignState
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.step import process as step_subprocess


def _wired_flow(tmp_path) -> EngineFlow:
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            top_module="gcd",
            origin_def=tmp_path / "origin.def",
            origin_verilog=tmp_path / "origin.v",
        ),
    )
    flow = EngineFlow(workspace)
    ledger = build_dynamic_flow_data(
        {"start_step": "synthesis", "end_step": "harden", "skip_steps": []}
    )
    flow.workspace.flow.data = ledger
    flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
    return flow


def _request(flow: EngineFlow, name: str):
    step = flow.get_workspace_step(name)
    assert step is not None
    return step, build_step_request(
        Path(flow.workspace.directory),
        flow.workspace.flow.steps(),
        step,
        attempt_id=f"attempt-{name}",
        layout_image=True,
    )


def _run_succeeded(flow: EngineFlow, name: str) -> None:
    """Mark the ledger record of *name* as the run the flow claims."""
    record = flow.get_step(name, "ecc") or flow.get_step(name, "dreamplace")
    assert record is not None
    record["state"] = StateEnum.Success.value


def test_every_step_rebuilds_from_its_request(tmp_path, monkeypatch):
    import chipcompiler.tools as tools

    flow = _wired_flow(tmp_path)
    real_create_step = tools.create_step
    # The parent built optional tools path-only; rebuild them the same way.
    monkeypatch.setattr(
        tools,
        "create_step",
        lambda **kwargs: real_create_step(**kwargs, check_dependency=False),
    )

    for step in flow.workspace_steps:
        wired, request = _request(flow, step.name)
        rebuilt = step_subprocess._build_requested_step(flow.workspace, request)

        assert (rebuilt.directory, rebuilt.input) == (wired.directory, wired.input), step.name
        if isinstance(wired.output, EccOutput) and step.name == StepEnum.STA.value:
            assert isinstance(rebuilt.output, EccOutput)
            assert rebuilt.output.spef == wired.output.spef


def test_sta_accepts_the_filled_design_and_rcx_parasitics(tmp_path):
    flow = _wired_flow(tmp_path)
    write_response(
        tmp_path / "18_rcx_ecc",
        StepResponse(
            step="rcx",
            tool="ecc",
            attempt_id="attempt-rcx",
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(),
            design_states=frozenset(),
            outputs={AnalysisData.PARASITICS: ()},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    _run_succeeded(flow, StepEnum.RCX.value)

    _step, request = _request(flow, StepEnum.STA.value)

    # The design comes from filler; each design data item from the step that
    # provided it.
    assert request.design_source == UpstreamResponse("13_filler_ecc", None)
    assert dict(request.upstream) == {
        DesignState.FILLED: UpstreamResponse("13_filler_ecc", None),
        DesignState.CLOCK_TREE: UpstreamResponse("09_cts_ecc", None),
        AnalysisData.PARASITICS: UpstreamResponse("18_rcx_ecc", "attempt-rcx"),
    }
    assert request.final_step is False


def test_a_request_accepts_only_the_run_the_ledger_claims(tmp_path):
    """A link to a step the ledger does not claim reads nothing.

    The upstream answered in an earlier run, but its record is no longer
    Success: the run was replaced or failed since. Its outputs are stale, so
    the request links it unanswered and the step fails closed on the data.
    """
    flow = _wired_flow(tmp_path)
    write_response(
        tmp_path / "18_rcx_ecc",
        StepResponse(
            step="rcx",
            tool="ecc",
            attempt_id="attempt-rcx",
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(),
            design_states=frozenset(),
            outputs={AnalysisData.PARASITICS: ()},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )

    step, request = _request(flow, StepEnum.STA.value)

    assert request.upstream[AnalysisData.PARASITICS] == UpstreamResponse("18_rcx_ecc", None)
    assert AnalysisData.PARASITICS in missing_design_data(request, step, declared_spef=None)


@pytest.mark.parametrize(("name", "final"), [("harden", True), ("placement", False)])
def test_only_the_last_ledger_step_is_final(tmp_path, name, final):
    _step, request = _request(_wired_flow(tmp_path), name)

    assert request.final_step is final


def test_a_step_outside_the_workspace_is_rejected(tmp_path):
    flow = _wired_flow(tmp_path)
    step = flow.get_workspace_step("placement")
    assert step is not None
    flow.workspace.directory = tmp_path / "elsewhere"

    with pytest.raises(ValueError, match="not inside the workspace"):
        build_step_request(
            Path(flow.workspace.directory),
            flow.workspace.flow.steps(),
            step,
            attempt_id="attempt",
            layout_image=True,
        )


def test_emir_links_the_pdn_and_power_to_the_steps_that_produced_them(tmp_path):
    _step, request = _request(_wired_flow(tmp_path), StepEnum.EMIR.value)

    assert {item: source.step_directory for item, source in request.upstream.items()} == {
        DesignState.FILLED: "13_filler_ecc",
        DesignState.PDN: "04_post_floorplan_ecc",
        AnalysisData.POWER: "20_power_analysis_ecc",
        AnalysisData.PARASITICS: "18_rcx_ecc",
    }


def test_routing_links_legality_to_the_last_legalizing_step(tmp_path):
    _step, request = _request(_wired_flow(tmp_path), StepEnum.ROUTING.value)

    assert {item: source.step_directory for item, source in request.upstream.items()} == {
        DesignState.LEGAL: "11_timing_optimization_placeopt",
        DesignState.CLOCK_TREE: "09_cts_ecc",
    }
