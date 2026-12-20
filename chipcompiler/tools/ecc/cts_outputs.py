"""Collect CTS timing and report artifacts and recover incomplete exports."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache

from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility.path import PathArg

from .clock_tree import capture_cts_clock_tree, clock_tree_stage_for_step, has_cts_clock_graph_api
from .module import ECCToolsModule
from .subflow import EccSubFlow, EccSubFlowEnum


@dataclass(frozen=True)
class CtsOutputs:
    clock_tree_graph: dict | None
    timing_quality: dict | None


def _cts_last_status(ecc_module: ECCToolsModule) -> dict | None:
    getter = getattr(ecc_module, "cts_last_status", None)
    status = getter() if callable(getter) else None
    return status if isinstance(status, dict) else None


def _has_positive_clock_timing(timing: dict) -> bool:
    """Identify timing that conflicts with a zero-clock classification."""
    clock_count = timing.get("clock_count")
    clocks = timing.get("clocks")
    return (
        timing.get("availability") == "available"
        or (isinstance(clock_count, int) and not isinstance(clock_count, bool) and clock_count > 0)
        or ("clocks" in timing and (not isinstance(clocks, list) or bool(clocks)))
    )


def _has_zero_clock_timing(timing: object) -> bool:
    if not isinstance(timing, dict):
        return False
    clock_count = timing.get("clock_count")
    clocks = timing.get("clocks")
    return (
        timing.get("availability") in ("no_clocks", "unavailable", None)
        and isinstance(clock_count, int)
        and not isinstance(clock_count, bool)
        and clock_count == 0
        and ("clocks" not in timing or (isinstance(clocks, list) and not clocks))
    )


def collect_cts_outputs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    sub_flow: EccSubFlow,
    cts_output: PathArg,
    *,
    run_ok: bool,
    save_geometry_snapshot: Callable[[], bool],
) -> CtsOutputs | None:
    completed = False
    try:
        # Later native calls can replace the status from synthesis.
        cts_status = _cts_last_status(ecc_module)
        diagnostics = (cts_status or {}).get("diagnostics") or ()
        init_diagnostics = (cts_status or {}).get("init_diagnostics") or ()
        for diagnostic in dict.fromkeys((*init_diagnostics, *diagnostics)):
            workspace.logger.warning("%s", diagnostic)

        if not run_ok:
            message = (cts_status or {}).get("message")
            workspace.logger.error(f"CTS failed: {message}" if message else "CTS failed")
            return None

        explicit_no_op = (cts_status or {}).get("code") == "no_op"
        capture_graph = clock_tree_stage_for_step(workspace, step.name) is not None
        clock_tree_graph = None
        native = getattr(ecc_module, "ecc", None)
        timing_exporter = getattr(ecc_module, "feature_cts_timing", None)
        if native is not None and not hasattr(native, "cts_timing_feature"):
            timing_exporter = None

        @cache
        def read_timing() -> object:
            return timing_exporter() if callable(timing_exporter) else None

        @cache
        def accept_output_failure() -> bool:
            if cts_status is not None and not explicit_no_op:
                return False

            has_graph_api = has_cts_clock_graph_api(ecc_module)
            graph = clock_tree_graph
            if has_graph_api and not capture_graph:
                # Probe the graph for no-op evidence even when geometry capture is disabled.
                graph = capture_cts_clock_tree(workspace, ecc_module)
            if graph is not None and graph["clocks"]:
                workspace.logger.warning("CTS no-op exemption refused: clock graph contains clocks")
                return False

            try:
                timing = read_timing()
            except Exception as exc:
                workspace.logger.warning("Could not inspect CTS timing: %s", exc)
                return False

            if isinstance(timing, dict) and _has_positive_clock_timing(timing):
                workspace.logger.warning("CTS no-op exemption refused: conflicting clock timing")
                return False
            if explicit_no_op:
                return True
            return graph is not None if has_graph_api else _has_zero_clock_timing(timing)

        if capture_graph:
            clock_tree_graph = capture_cts_clock_tree(workspace, ecc_module)

        report_failed = ecc_module.report_cts(output=cts_output) is False
        if report_failed:
            # The evidence probes can replace the report status.
            message = (_cts_last_status(ecc_module) or {}).get("message")
            if not accept_output_failure():
                workspace.logger.error(
                    f"CTS report failed: {message}" if message else "CTS report failed"
                )
                return None

        map_path = step.feature.map
        map_failed = ecc_module.feature_cts_map(json_path=map_path or "") is False
        if map_failed:
            if not accept_output_failure():
                workspace.logger.error("CTS feature map failed")
                return None
            if map_path:
                try:
                    map_path.unlink(missing_ok=True)
                except OSError as exc:
                    workspace.logger.error("Failed to remove CTS feature map %s: %s", map_path, exc)
                    return None

        timing = read_timing()
        if (
            timing_exporter is not None
            and not isinstance(timing, dict)
            and not accept_output_failure()
        ):
            workspace.logger.error("CTS timing feature export failed")
            return None

        legacy_no_op_candidate = (
            cts_status is None
            and isinstance(timing, dict)
            and not _has_positive_clock_timing(timing)
        )
        no_op = (
            report_failed
            or map_failed
            or ((explicit_no_op or legacy_no_op_candidate) and accept_output_failure())
        )
        outputs = CtsOutputs(
            clock_tree_graph=clock_tree_graph,
            timing_quality=timing if isinstance(timing, dict) and not no_op else None,
        )
        sub_flow.update_step(step_name=EccSubFlowEnum.run_CTS.value, state=StateEnum.Success)
        completed = True
        return outputs
    finally:
        if not completed:
            sub_flow.update_step(step_name=EccSubFlowEnum.run_CTS.value, state=StateEnum.Imcomplete)
            if run_ok:
                try:
                    save_geometry_snapshot()
                except Exception as exc:
                    workspace.logger.warning("Failed to preserve CTS geometry snapshot: %s", exc)
