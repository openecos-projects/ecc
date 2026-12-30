"""The rsp.json a step publishes carries its design states, outputs and warnings."""

from chipcompiler.data import EccOutput, EccStep, StepEnum, YosysOutput, YosysStep
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepResponse,
    build_step_response,
    missing_design_data,
)
from chipcompiler.data.types import AnalysisData, DesignState
from test.data.handshake.helpers import _LEGALIZED, _publish, _request, _route_request


def test_routing_without_a_clock_tree_is_published_with_a_warning(tmp_path):
    _publish(tmp_path, "legalization_dreamplace", _LEGALIZED)
    request = _route_request(tmp_path, "attempt-legal")
    routed_def = tmp_path / "routing_ecc" / "output" / "gcd_routing.def.gz"
    routed_def.parent.mkdir(parents=True)
    routed_def.write_text("", encoding="utf-8")
    step = EccStep(name="routing", output=EccOutput(def_=routed_def, verilog=tmp_path / "absent.v"))

    response = build_step_response(request, step, succeeded=True, declared_spef=None)

    assert response == StepResponse(
        step="routing",
        tool="ecc",
        attempt_id="attempt-routing",
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(def_=routed_def),
        design_states=_LEGALIZED | {DesignState.ROUTED},
        outputs={},
        design_source=request.design_source,
        upstream=request.upstream,
        warnings=frozenset({DesignState.CLOCK_TREE}),
    )


def test_a_declared_design_is_trusted_to_carry_what_the_chain_built(tmp_path):
    request = _request(tmp_path, StepEnum.ROUTING.value, {})

    response = build_step_response(
        request, EccStep(name="routing"), succeeded=True, declared_spef=None
    )

    # Every state the rtl2gds chain builds before routing, as the flow plan assumes.
    assert (response.design_states, response.warnings) == (
        frozenset(
            {
                DesignState.RTL,
                DesignState.NETLIST,
                DesignState.FLOORPLAN,
                DesignState.MACROS_PLACED,
                DesignState.PDN,
                DesignState.PLACED,
                DesignState.LEGAL,
                DesignState.CLOCK_TREE,
                DesignState.ROUTED,
            }
        ),
        frozenset(),
    )


def test_a_response_from_another_run_of_the_upstream_step_is_not_trusted(tmp_path):
    _publish(tmp_path, "legalization_dreamplace", _LEGALIZED)
    request = _route_request(tmp_path, "attempt-older")

    response = build_step_response(
        request, EccStep(name="routing"), succeeded=True, declared_spef=None
    )

    assert response.design_states == frozenset({DesignState.ROUTED})
    assert missing_design_data(request, EccStep(name="routing"), declared_spef=None) == frozenset(
        {DesignState.LEGAL}
    )


def test_rcx_publishes_its_parasitics(tmp_path):
    spef = (tmp_path / "rcx_ecc/output/gcd_rcworst_25C.spef",)
    request = _request(tmp_path, StepEnum.RCX.value, {})
    step = EccStep(name="rcx", output=EccOutput(spef=list(spef)))

    response = build_step_response(request, step, succeeded=True, declared_spef=None)

    assert response.outputs == {AnalysisData.PARASITICS: spef}


def test_a_failed_step_publishes_no_outputs(tmp_path):
    request = _request(tmp_path, StepEnum.RCX.value, {})
    step = EccStep(name="rcx", output=EccOutput(spef=[tmp_path / "x.spef"]))

    response = build_step_response(request, step, succeeded=False, declared_spef=None)

    assert (response.status, response.design, response.outputs, response.design_states) == (
        ResponseStatus.FAILED,
        DesignFiles(),
        {},
        frozenset(),
    )


def test_synthesis_publishes_the_golden_netlist(tmp_path):
    golden = tmp_path / "synthesis_yosys/output/gcd_synthesis_golden.v"
    request = _request(tmp_path, StepEnum.SYNTHESIS.value, {})
    step = YosysStep(name="synthesis", output=YosysOutput(golden_verilog=golden))

    response = build_step_response(request, step, succeeded=True, declared_spef=None)

    assert response.outputs == {AnalysisData.GOLDEN_NETLIST: (golden,)}


def test_emir_after_a_failed_rcx_is_published_with_a_parasitics_warning(tmp_path):
    from chipcompiler.data.handshake import UpstreamResponse
    from test.data.handshake.helpers import answer
    from test.flow_fixture import publish_response

    answer(tmp_path, "rcx_ecc", "attempt-rcx", status=ResponseStatus.FAILED)
    power = publish_response(tmp_path, "power_analysis_ecc")
    request = _request(
        tmp_path,
        StepEnum.EMIR.value,
        {
            DesignState.FILLED: power,
            AnalysisData.POWER: power,
            AnalysisData.PARASITICS: UpstreamResponse("rcx_ecc", "attempt-rcx"),
        },
        design_source=power,
    )

    response = build_step_response(
        request, EccStep(name="emir"), succeeded=True, declared_spef=None
    )

    assert response.warnings == frozenset({AnalysisData.PARASITICS})


def test_emir_reading_the_declared_spef_is_published_without_a_parasitics_warning(tmp_path):
    from test.flow_fixture import publish_response

    power = publish_response(tmp_path, "power_analysis_ecc")
    request = _request(
        tmp_path,
        StepEnum.EMIR.value,
        {DesignState.FILLED: power, AnalysisData.POWER: power},
        design_source=power,
    )

    response = build_step_response(
        request, EccStep(name="emir"), succeeded=True, declared_spef=tmp_path / "gcd.spef"
    )

    assert response.warnings == frozenset()


def test_rcx_response_preserves_worker_corner_order(tmp_path):
    out = tmp_path / "rcx_ecc/output"
    out.mkdir(parents=True)
    files = (out / "gcd_worst_125C.spef", out / "gcd_best_25C.spef")
    for path in files:
        path.write_text("*SPEF\n", encoding="utf-8")
    step = EccStep(name="rcx", output=EccOutput(dir=out, spef=list(files)))
    request = _request(tmp_path, StepEnum.RCX.value, {})
    response = build_step_response(request, step, succeeded=True, declared_spef=None)
    assert response.outputs == {AnalysisData.PARASITICS: files}
