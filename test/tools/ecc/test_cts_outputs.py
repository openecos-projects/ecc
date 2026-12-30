from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from chipcompiler.data import EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc.cts_outputs import CtsOutputs, collect_cts_outputs
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


class CtsExportCase:
    def __init__(self, tmp_path):
        self.logger = Mock()
        self.workspace = Workspace(directory=tmp_path, logger=self.logger)
        self.workspace.parameters.data["geometry"] = {"clock_tree": False}
        self.step = EccStep(name=StepEnum.CTS.value)
        self.native = SimpleNamespace(
            cts_report=Mock(return_value=True),
            feature_cts_eval=Mock(return_value=True),
            cts_timing_feature=Mock(return_value={}),
        )
        self.module = Mock(
            ecc=self.native,
            report_cts=self.native.cts_report,
            feature_cts_map=self.native.feature_cts_eval,
        )
        self.subflow = Mock()
        self.recover = Mock(return_value=True)

    def collect(self, *, status=None, run_ok=True, report_status=None):
        if status is not None or report_status is not None:
            self.native.cts_last_status = Mock(side_effect=[status, report_status])
        self.module.cts_last_status = getattr(self.native, "cts_last_status", None)
        self.module.feature_cts_timing = getattr(self.native, "cts_timing_feature", None)
        self.module.clock_tree_graph = getattr(self.native, "cts_clock_graph", None)
        return collect_cts_outputs(
            self.workspace,
            self.step,
            self.module,
            self.subflow,
            "",
            run_ok=run_ok,
            save_geometry_snapshot=self.recover,
        )

    def assert_run_state(self, state):
        self.subflow.update_step.assert_called_once_with(
            step_name=EccSubFlowEnum.run_CTS.value, state=state
        )


@pytest.fixture
def case(tmp_path):
    return CtsExportCase(tmp_path)


@pytest.mark.parametrize("run_ok", [True, False])
def test_logs_native_diagnostics_in_order(case, run_ok):
    status = {
        "code": "ok" if run_ok else "flow_error",
        "message": "Clock synthesis failed",
        "init_diagnostics": ["init warning", "repeated warning", "init warning"],
        "diagnostics": ["repeated warning", "flow warning"],
    }

    assert case.collect(run_ok=run_ok, status=status) == (CtsOutputs(None, {}) if run_ok else None)

    assert case.logger.warning.call_args_list == [
        call("%s", "init warning"),
        call("%s", "repeated warning"),
        call("%s", "flow warning"),
    ]
    if run_ok:
        case.logger.error.assert_not_called()
    else:
        case.logger.error.assert_called_once_with("CTS failed: Clock synthesis failed")
        case.native.cts_report.assert_not_called()
    case.recover.assert_not_called()


@pytest.mark.parametrize(
    "capture,graph,warning",
    [
        pytest.param(True, {"clocks": [{"name": "clk"}]}, None, id="timed"),
        pytest.param(True, {"clocks": []}, None, id="empty"),
        pytest.param(True, RuntimeError("FastSTA context missing"), "FastSTA", id="error"),
        pytest.param(True, {}, "invalid data", id="invalid"),
        pytest.param(False, None, None, id="disabled"),
    ],
)
def test_captures_graph_before_export_only_when_requested(case, capture, graph, warning):
    case.workspace.parameters.data["geometry"] = {"clock_tree": capture}
    native_calls = Mock()
    graph_exporter = Mock(return_value=graph)
    if isinstance(graph, RuntimeError):
        graph_exporter.side_effect = graph
    native_calls.attach_mock(graph_exporter, "graph")
    native_calls.attach_mock(case.native.cts_report, "report")
    native_calls.attach_mock(case.native.feature_cts_eval, "feature_map")
    native_calls.attach_mock(case.native.cts_timing_feature, "timing")
    case.native.cts_clock_graph = graph_exporter

    expected_graph = graph if capture and isinstance(graph, dict) and not warning else None
    assert case.collect(status={"code": "ok"}) == CtsOutputs(expected_graph, {})

    assert [entry[0] for entry in native_calls.mock_calls] == [
        *(["graph"] if capture else []),
        "report",
        "feature_map",
        "timing",
    ]
    if warning:
        message, *args = case.logger.warning.call_args.args
        assert warning in message % tuple(args)
        assert "topology only" in message
    else:
        case.logger.warning.assert_not_called()


@pytest.mark.parametrize(
    "failed_output,error",
    [
        ("cts_report", "CTS report failed: Could not write report"),
        ("feature_cts_eval", "CTS feature map failed"),
    ],
)
@pytest.mark.parametrize("code", ["ok", "no_op"])
def test_handles_false_report_or_map(case, code, failed_output, error):
    getattr(case.native, failed_output).return_value = False

    result = case.collect(
        status={"code": code},
        report_status={"code": "report_error", "message": "Could not write report"},
    )

    if code == "no_op":
        assert result == CtsOutputs(None, None)
        case.assert_run_state(StateEnum.Success)
        case.logger.error.assert_not_called()
        case.recover.assert_not_called()
    else:
        assert result is None
        case.assert_run_state(StateEnum.Imcomplete)
        case.logger.error.assert_called_once_with(error)
        case.recover.assert_called_once_with()
        case.native.cts_timing_feature.assert_not_called()
        if failed_output == "cts_report":
            case.native.feature_cts_eval.assert_not_called()


@pytest.fixture
def stale_cts_map(case, tmp_path):
    map_path = tmp_path / "feature" / "cts.map.json"
    map_path.parent.mkdir()
    map_path.write_text('{"clock": "clk"}')
    case.step.feature.map = map_path
    case.native.feature_cts_eval.return_value = False
    return map_path


@pytest.mark.parametrize("code", ["no_op", "ok"], ids=["zero-clock", "active"])
def test_failed_map_export_on_rerun(case, stale_cts_map, code):
    result = case.collect(status={"code": code})

    if code == "no_op":
        assert result == CtsOutputs(None, None)
        assert not stale_cts_map.exists()
        case.assert_run_state(StateEnum.Success)
        case.recover.assert_not_called()
    else:
        assert result is None
        assert stale_cts_map.is_file()
        case.assert_run_state(StateEnum.Imcomplete)
        case.recover.assert_called_once_with()


def test_zero_clock_rerun_fails_if_stale_map_cannot_be_removed(case, stale_cts_map):
    error = PermissionError("map removal denied")
    with patch.object(type(stale_cts_map), "unlink", autospec=True, side_effect=error) as unlink:
        assert case.collect(status={"code": "no_op"}) is None

    unlink.assert_called_once_with(stale_cts_map, missing_ok=True)
    assert stale_cts_map.is_file()
    case.assert_run_state(StateEnum.Imcomplete)
    case.logger.error.assert_called_once_with(
        "Failed to remove CTS feature map %s: %s", stale_cts_map, error
    )
    case.recover.assert_called_once_with()


@pytest.mark.parametrize(
    "graph,timing,accepted",
    [
        pytest.param({"clocks": []}, {"clock_count": 0, "clocks": []}, True, id="empty-graph"),
        pytest.param({"clocks": []}, {}, True, id="empty-graph-only"),
        pytest.param(
            {"clocks": []}, {"availability": "unavailable"}, True, id="unavailable-timing"
        ),
        pytest.param({"clocks": []}, False, True, id="invalid-timing-empty-graph"),
        pytest.param(None, {"availability": "no_clocks", "clock_count": 0}, True, id="no-clocks"),
        pytest.param(None, {"clock_count": 0}, True, id="zero-clock-count"),
        pytest.param(None, False, False, id="invalid-timing-no-graph"),
        pytest.param(None, {}, False, id="no-evidence"),
        pytest.param({"clocks": [{"name": "clk"}]}, {}, False, id="populated-graph"),
        pytest.param({"clocks": []}, {"clocks": [{"clock": "clk"}]}, False, id="timing-list"),
        pytest.param({"clocks": []}, {"clock_count": 1}, False, id="timing-count"),
        pytest.param({"clocks": []}, {"availability": "available"}, False, id="available"),
        pytest.param({}, {"clock_count": 0}, False, id="invalid-native-graph"),
        pytest.param(RuntimeError("graph failed"), {"clock_count": 0}, False, id="graph-error"),
        pytest.param(None, RuntimeError("timing failed"), False, id="timing-error"),
    ],
)
@pytest.mark.parametrize("capture", [False, True])
def test_legacy_failed_exports_require_zero_clock_evidence(case, graph, timing, accepted, capture):
    case.workspace.parameters.data["geometry"] = {"clock_tree": capture}
    if graph is not None:
        case.native.cts_clock_graph = Mock(return_value=graph)
        if isinstance(graph, Exception):
            case.native.cts_clock_graph.side_effect = graph
    if isinstance(timing, Exception):
        case.native.cts_timing_feature.side_effect = timing
    else:
        case.native.cts_timing_feature.return_value = timing
    case.native.cts_report.return_value = False
    case.native.feature_cts_eval.return_value = False

    result = case.collect()

    if graph is not None:
        case.native.cts_clock_graph.assert_called_once_with()
    if isinstance(graph, dict) and graph.get("clocks"):
        case.native.cts_timing_feature.assert_not_called()
    else:
        case.native.cts_timing_feature.assert_called_once_with()
    if accepted:
        assert result == CtsOutputs(
            graph if capture and isinstance(graph, dict) else None,
            None,
        )
        case.assert_run_state(StateEnum.Success)
        case.recover.assert_not_called()
    else:
        assert result is None
        case.assert_run_state(StateEnum.Imcomplete)
        case.recover.assert_called_once_with()


@pytest.mark.parametrize(
    "clocks",
    [pytest.param({"clk": {"sink_count": 10}}, id="dict"), "clk", None],
)
@pytest.mark.parametrize(
    "status,graph",
    [
        pytest.param(None, None, id="no-graph-api"),
        pytest.param(None, {"clocks": []}, id="empty-graph"),
        pytest.param({"code": "no_op"}, {"clocks": []}, id="explicit-no-op"),
    ],
)
def test_malformed_timing_clocks_do_not_excuse_failed_exports(case, status, graph, clocks):
    if graph is not None:
        case.native.cts_clock_graph = Mock(return_value=graph)
    case.native.cts_report.return_value = False
    case.native.feature_cts_eval.return_value = False
    case.native.cts_timing_feature.return_value = {"clock_count": 0, "clocks": clocks}

    assert case.collect(status=status) is None

    case.assert_run_state(StateEnum.Imcomplete)
    case.recover.assert_called_once_with()


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("report_ok", [False, True])
@pytest.mark.parametrize(
    "graph,timing,evidence",
    [
        pytest.param({"clocks": [{"name": "clk"}]}, {}, "clock graph", id="graph"),
        pytest.param({"clocks": []}, {"clock_count": 1}, "timing", id="timing-count"),
        pytest.param(None, {"clocks": [{"clock": "clk"}]}, "timing", id="timing-list"),
    ],
)
def test_explicit_no_op_rejects_conflicting_clock_evidence(
    case, capture, report_ok, graph, timing, evidence
):
    case.workspace.parameters.data["geometry"] = {"clock_tree": capture}
    if graph is not None:
        case.native.cts_clock_graph = Mock(return_value=graph)
    case.native.cts_report.return_value = report_ok
    case.native.cts_timing_feature.return_value = timing

    result = case.collect(status={"code": "no_op"})

    if report_ok:
        assert result == CtsOutputs(graph if capture else None, timing)
        case.assert_run_state(StateEnum.Success)
        case.recover.assert_not_called()
    else:
        assert result is None
        case.assert_run_state(StateEnum.Imcomplete)
        case.recover.assert_called_once_with()
    assert any(evidence in entry.args[0] for entry in case.logger.warning.call_args_list)


@pytest.mark.parametrize("availability", ["no_clocks", "unavailable"])
@pytest.mark.parametrize("code,report_ok", [("no_op", True), ("no_op", False), ("ok", True)])
def test_keeps_structured_timing_only_for_active_runs(case, availability, code, report_ok):
    timing = {"availability": availability, "clock_count": 0, "clocks": []}
    case.native.cts_timing_feature.return_value = timing
    case.native.cts_report.return_value = report_ok

    assert case.collect(status={"code": code}) == CtsOutputs(None, timing if code == "ok" else None)
    case.assert_run_state(StateEnum.Success)
    case.recover.assert_not_called()


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("availability", ["no_clocks", "unavailable", None])
@pytest.mark.parametrize(
    "graph",
    [
        pytest.param(None, id="no-graph-api"),
        pytest.param({"clocks": []}, id="empty-graph"),
        pytest.param({"clocks": [{"name": "clk"}]}, id="populated-graph"),
    ],
)
def test_legacy_successful_exports_normalize_confirmed_zero_clock_timing(
    case, capture, availability, graph
):
    case.workspace.parameters.data["geometry"] = {"clock_tree": capture}
    timing = {"availability": availability, "clock_count": 0, "clocks": []}
    case.native.cts_timing_feature.return_value = timing
    if graph is not None:
        case.native.cts_clock_graph = Mock(return_value=graph)

    assert case.collect() == CtsOutputs(
        graph if capture else None,
        timing if graph and graph["clocks"] else None,
    )

    case.assert_run_state(StateEnum.Success)
    case.native.cts_timing_feature.assert_called_once_with()
    if graph is not None:
        case.native.cts_clock_graph.assert_called_once_with()
    case.recover.assert_not_called()


@pytest.mark.parametrize(
    "timing",
    [
        {"availability": "available", "clock_count": 0},
        {"availability": "unavailable", "clock_count": 1},
        {"availability": "unavailable", "clock_count": 0, "clocks": [{"clock": "clk"}]},
    ],
)
def test_legacy_active_timing_skips_graph_probe(case, timing):
    case.native.cts_timing_feature.return_value = timing
    case.native.cts_clock_graph = Mock(return_value={"clocks": []})

    assert case.collect() == CtsOutputs(None, timing)

    case.native.cts_clock_graph.assert_not_called()


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize(
    "graph,timing,keep_timing,probe_graph",
    [
        pytest.param(
            {"clocks": []}, {"availability": "unavailable"}, False, True, id="empty-graph"
        ),
        pytest.param(
            {"clocks": [{"name": "clk"}]},
            {"availability": "unavailable"},
            True,
            True,
            id="populated-graph",
        ),
        pytest.param(
            {"clocks": []},
            {"availability": "available", "clock_count": 1, "clocks": [{"name": "clk"}]},
            True,
            False,
            id="active-timing",
        ),
    ],
)
def test_legacy_timing_is_independent_of_graph_capture(
    case, capture, graph, timing, keep_timing, probe_graph
):
    case.workspace.parameters.data["geometry"] = {"clock_tree": capture}
    case.native.cts_clock_graph = Mock(return_value=graph)
    case.native.cts_timing_feature.return_value = timing

    assert case.collect() == CtsOutputs(graph if capture else None, timing if keep_timing else None)

    case.assert_run_state(StateEnum.Success)
    assert case.native.cts_clock_graph.call_args_list == (
        [call()] if capture or probe_graph else []
    )
    case.native.cts_timing_feature.assert_called_once_with()
    case.recover.assert_not_called()


@pytest.mark.parametrize("payload", [False, None, [], "unexpected timing"])
@pytest.mark.parametrize("code", ["ok", "no_op"])
def test_validates_invoked_timing_export(case, payload, code):
    case.native.cts_timing_feature.return_value = payload

    result = case.collect(status={"code": code})

    case.native.cts_timing_feature.assert_called_once_with()
    if code == "no_op":
        assert result == CtsOutputs(None, None)
        case.assert_run_state(StateEnum.Success)
        case.recover.assert_not_called()
    else:
        assert result is None
        case.assert_run_state(StateEnum.Imcomplete)
        case.logger.error.assert_called_once_with("CTS timing feature export failed")
        case.recover.assert_called_once_with()


def test_missing_native_timing_exporter_is_optional(case):
    del case.native.cts_timing_feature

    assert case.collect(status={"code": "ok"}) == CtsOutputs(None, None)

    case.assert_run_state(StateEnum.Success)
    case.recover.assert_not_called()


@pytest.mark.parametrize("run_ok", [False, True])
def test_recovers_geometry_after_status_exception_only_when_synthesis_succeeded(case, run_ok):
    error = RuntimeError("CTS status read failed")
    case.native.cts_last_status = Mock(side_effect=error)

    with pytest.raises(RuntimeError, match="CTS status read failed") as raised:
        case.collect(run_ok=run_ok)

    assert raised.value is error
    case.assert_run_state(StateEnum.Imcomplete)
    case.native.cts_report.assert_not_called()
    assert case.recover.call_args_list == ([call()] if run_ok else [])


@pytest.mark.parametrize("failed_output", ["cts_report", "feature_cts_eval", "cts_timing_feature"])
def test_recovers_geometry_and_propagates_export_exception(case, failed_output):
    output_error = RuntimeError("native CTS output error")
    getattr(case.native, failed_output).side_effect = output_error
    case.recover.side_effect = RuntimeError("snapshot failed")

    with pytest.raises(RuntimeError, match="native CTS output error") as raised:
        case.collect(status={"code": "ok"})

    assert raised.value is output_error
    case.assert_run_state(StateEnum.Imcomplete)
    case.recover.assert_called_once_with()
    case.logger.warning.assert_called_once_with(
        "Failed to preserve CTS geometry snapshot: %s", case.recover.side_effect
    )
    if failed_output == "cts_report":
        case.native.feature_cts_eval.assert_not_called()
