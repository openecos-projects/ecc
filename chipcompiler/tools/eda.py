#!/usr/bin/env python
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path

from chipcompiler.data import (
    EccOutput,
    StepMetrics,
    ToolName,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data import (
    log_workspace_step as log_workspace_step,
)
from chipcompiler.data.types import SkippableStepEnum, inserted_step_kind
from chipcompiler.tools.registry import checks_dependency, load_tool, tool_spec

logger = logging.getLogger(__name__)

# Compatibility name for callers of the former loader entry point.
load_eda_module = load_tool


def create_step(
    workspace: Workspace,
    step: str,
    eda: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    *,
    input_gds: Path | None = None,
    step_directory: Path | None = None,
    initialize_config: bool = False,
    check_dependency: bool = True,
    extra_manifests: tuple = (),
) -> WorkspaceStep | None:
    """
    Create and return an EDA tool instance based on the given step and eda tool name.
    """
    # Unselected optional tools only need a path-only step to preserve the
    # positional input chain; importing them can trigger expensive native
    # builds before the selected-step dependency check even runs.
    spec = tool_spec(eda)
    if not check_dependency and spec is not None and spec.deferred:
        return _build_deferred_step(
            workspace,
            step,
            eda,
            input_def,
            input_verilog,
            input_db,
            output_def,
            output_verilog,
            output_gds,
            step_directory,
            input_gds=input_gds,
        )

    # check eda tool exist (supports both built-in tools and dynamic plugin manifests!)
    dep_flag = checks_dependency(eda, requested=check_dependency)
    eda_module = (
        load_tool(eda, check_dependency=dep_flag, extra_manifests=extra_manifests)
        if extra_manifests
        else load_tool(eda, check_dependency=dep_flag)
    )
    if eda_module is None or not hasattr(eda_module, "build_step"):
        return None

    # build step
    workspace_step = eda_module.build_step(
        workspace=workspace,
        step_name=step,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        step_directory=step_directory,
        input_gds=input_gds,
    )

    # build step sub workspace
    eda_module.build_step_space(workspace_step)

    if initialize_config:
        eda_module.build_step_config(workspace, workspace_step)

    return workspace_step


def _build_deferred_step(
    workspace: Workspace,
    step_name: str,
    eda: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None,
    output_def: Path | None,
    output_verilog: Path | None,
    output_gds: Path | None,
    step_directory: Path | None,
    *,
    input_gds: Path | None = None,
) -> WorkspaceStep:
    """Build an unselected optional step without importing its EDA package.

    Existing-workspace reruns still need a complete positional chain so the
    selected step receives the persisted predecessor outputs. The core ECC
    builder supplies that path-only representation; no directories or config
    files are initialized for the deferred step.
    """
    from chipcompiler.tools.ecc import builder as ecc_builder

    if eda == ToolName.SIZER:
        # The sizer builder module owns its step shape; importing it is safe
        # (rosettakit is imported lazily inside its functions).
        from chipcompiler.tools.ecc_sizer.builder import deferred_step

        return deferred_step(
            workspace,
            step_name,
            input_def,
            input_verilog,
            input_db,
            output_def,
            output_verilog,
            step_directory=step_directory,
        )

    return ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        step_directory=step_directory,
        tool=eda,
        input_gds=input_gds,
    )


def run_step(
    workspace: Workspace,
    step: WorkspaceStep,
    ecc_module=None,
    *,
    replay_attempt: str | None = None,
    replay_managed: bool = False,
) -> bool:
    return run_step_with_capture(
        workspace,
        step,
        ecc_module,
        _run_step,
        replay_attempt=replay_attempt,
        replay_managed=replay_managed,
    )


def run_step_report(
    workspace: Workspace,
    step: WorkspaceStep,
    ecc_module=None,
    *,
    replay_attempt: str | None = None,
    replay_managed: bool = False,
    extra_manifests: tuple = (),
):
    """Run a step with replay/display capture and return a typed StepReport (P0-N05 / P0-15)."""
    from chipcompiler.tools.protocol import StepReport

    captured: list[StepReport] = []

    def _invoke(ws: Workspace, st: WorkspaceStep, mod: object):
        rep = _run_step(ws, st, mod, extra_manifests=extra_manifests)
        if isinstance(rep, StepReport):
            captured.append(rep)
        return rep

    ok = run_step_with_capture(
        workspace,
        step,
        ecc_module,
        _invoke,
        replay_attempt=replay_attempt,
        replay_managed=replay_managed,
    )
    if captured:
        return captured[-1]
    return StepReport(
        step_id=str(step.name or "step"),
        attempt_id=str(os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step.name}"),
        tool_id=str(step.tool or "unknown"),
        status="ok" if ok else "failed",
    )


def run_step_with_capture(
    workspace: Workspace,
    step: WorkspaceStep,
    ecc_module,
    run_tool: Callable[[Workspace, WorkspaceStep, object], object],
    *,
    replay_attempt: str | None = None,
    replay_managed: bool = False,
) -> bool:
    from chipcompiler.replay.capture import capture_step
    from chipcompiler.replay.diagnostics import CHECKS
    from chipcompiler.tools.protocol import StepReport

    from . import geometry_display

    try:
        display_started_ns = geometry_display.begin(step)
    except Exception:
        workspace._runtime_publication_degraded = True
        logger.warning("Cannot prepare display data for %s", step.name, exc_info=True)
        display_started_ns = None
    with capture_step(
        workspace, step, attempt_id=replay_attempt, managed_by_parent=replay_managed
    ) as outcome:
        raw_res = run_tool(workspace, step, ecc_module)
        outcome["ok"] = (
            (raw_res.status == "ok") if isinstance(raw_res, StepReport) else (raw_res is True)
        )
        if outcome["ok"] and step.name == SkippableStepEnum.POST_ROUTE_LEC:
            from chipcompiler.data.flow.options import geometry_snapshot_requested

            from .lec_layout import save_checked_layout

            if geometry_snapshot_requested(workspace) and not save_checked_layout(
                workspace, step, ecc_module
            ):
                workspace._runtime_publication_degraded = True
        if display_started_ns is not None and (
            outcome["ok"] or (inserted_step_kind(step.name) or step.name) in CHECKS
        ):
            try:
                geometry_display.publish(
                    step, display_started_ns, require_fresh_manifest=not outcome["ok"]
                )
            except Exception:
                workspace._runtime_publication_degraded = True
                logger.warning("Cannot publish display data for %s", step.name, exc_info=True)
        return outcome["ok"]


def _install_native_crash_guard(ecc_module, *, tool_id: str = "") -> None:
    """Install ecc-tools C++ async-signal-safe crash handler fail-closed (P1-10, P1-N10).

    - When the supervisor supplies `ECOS_CRASH_PIPE_FD` for an in-process native tool (`ecc`),
      a missing `ecc_module` or missing/failing `install_crash_handler_fd` MUST fail closed.
    - Whenever `ecc_module` is provided, it MUST expose a working crash handler installer.
    """
    pipe_fd_env = os.environ.get("ECOS_CRASH_PIPE_FD", "").strip()
    if ecc_module is None:
        if pipe_fd_env and tool_id == "ecc":
            raise RuntimeError(
                "Supervisor set ECOS_CRASH_PIPE_FD for native in-process tool 'ecc' "
                "but ecc_module is None"
            )
        return
    install_fd_fn = getattr(ecc_module, "install_crash_handler_fd", None)
    install_fn = getattr(ecc_module, "install_crash_handler", None)
    if pipe_fd_env:
        if not callable(install_fd_fn):
            raise RuntimeError(
                "Supervisor set ECOS_CRASH_PIPE_FD but ecc_module does not expose "
                "install_crash_handler_fd"
            )
        disable_core = True
        ok = bool(install_fd_fn(int(pipe_fd_env), disable_core))
        if not ok:
            raise RuntimeError(f"ecc-tools install_crash_handler_fd({pipe_fd_env}) returned False")
        return
    if not callable(install_fn):
        raise RuntimeError("ecc_module does not expose install_crash_handler (fail-closed P1-10)")
    disable_core = True
    ok = bool(install_fn("", disable_core))
    if not ok:
        raise RuntimeError("ecc-tools install_crash_handler() returned False")


def _run_step(
    workspace: Workspace,
    step: WorkspaceStep,
    ecc_module=None,
    *,
    extra_manifests: tuple = (),
    runner=None,
):
    """Run the given step through the authoritative SPI ToolAdapter + ManagedToolRunner chain
    (P0-N05, P0-15).

    ALWAYS returns a typed `StepReport` and NEVER mutates frozen `WorkspaceStep` objects.
    """
    from dataclasses import replace

    from chipcompiler.engine.step.managed import ProcessManagedToolRunner
    from chipcompiler.engine.storage.generations import GenerationStore
    from chipcompiler.tools.protocol import (
        ProbeContext,
        StepReport,
        child_termination_collector,
        deduplicate_child_terminations,
        get_active_attempt_id,
        get_active_upstream_generations,
        is_in_step_worker,
        merge_upstream_generations,
    )
    from chipcompiler.tools.registry import load_tool_adapter

    step_id = str(step.name or "step")
    tool_id = str(step.tool or "unknown")
    attempt_id = str(
        get_active_attempt_id()
        or getattr(step, "attempt_id", None)
        or os.environ.get("ECOS_ATTEMPT_ID")
        or f"att_{step_id}"
    )

    # 1. Load & probe authoritative SPI ToolAdapter (P0-N05).
    check_dep = checks_dependency(step.tool)
    try:
        adapter = load_tool_adapter(
            step.tool,
            extra_manifests=extra_manifests,
            check_dependency=check_dep,
        )
    except Exception as exc:
        logger.error("SPI tool adapter validation failed for %s: %s", step.tool, exc)
        return StepReport(step_id=step_id, attempt_id=attempt_id, tool_id=tool_id, status="failed")

    # 2. Enforce ADR-D2 pre-write NFS lock capability gate on the step directory (P0-N04).
    if step.directory:
        GenerationStore(Path(step.directory), step_id).ensure_write_safe()

    # 3. Install ecc-tools native C++ crash handler & RLIMIT_CORE=0 in production worker (P1-10,
    # P1-N10).
    _install_native_crash_guard(ecc_module, tool_id=tool_id)

    managed_runner = runner if runner is not None else ProcessManagedToolRunner()

    # R10-08: Construct immutable authoritative upstream provenance BEFORE invoking any adapter
    # (both built-in workspace adapters and generic SPI plugins).
    raw_upstream = getattr(step, "upstream_generation_ids", {})
    step_upstream = (
        {str(k): str(v) for k, v in raw_upstream.items() if k and v}
        if isinstance(raw_upstream, Mapping)
        else {}
    )
    workspace_upstream = merge_upstream_generations(
        get_active_upstream_generations(),
        step_upstream,
    )

    # 4. Execute through the loaded ToolAdapter instance WITHOUT mutating frozen `step`!
    run_ws_fn = getattr(adapter, "run_workspace_step", None)
    if callable(run_ws_fn):
        with child_termination_collector() as collected_terms:
            report = run_ws_fn(
                workspace=workspace,
                step=step,
                ecc_module=ecc_module,
                runner=managed_runner,
            )
        if isinstance(report, StepReport):
            merged_upstream = merge_upstream_generations(
                workspace_upstream,
                report.upstream_generation_ids,
            )
            merged_terms = (
                tuple(
                    deduplicate_child_terminations(
                        [*report.child_terminations, *collected_terms],
                        attempt_id=attempt_id,
                    )
                )
                if collected_terms or report.child_terminations
                else report.child_terminations
            )
            if merged_terms != report.child_terminations or merged_upstream != dict(
                report.upstream_generation_ids
            ):
                return replace(
                    report,
                    child_terminations=merged_terms,
                    upstream_generation_ids=merged_upstream,
                )
            return report
        return StepReport(
            step_id=step_id,
            attempt_id=attempt_id,
            tool_id=tool_id,
            status="ok" if report is True else "failed",
            child_terminations=tuple(
                deduplicate_child_terminations(collected_terms, attempt_id=attempt_id)
            ),
            upstream_generation_ids=workspace_upstream,
        )

    # Generic SPI plugin path (Stage C external ToolAdapter plugins without legacy module wrapper):
    if check_dep:
        probe_res = adapter.probe(ProbeContext(workspace_dir=Path(workspace.directory)))
        if not probe_res.available:
            logger.error(
                "SPI tool adapter probe unavailable for %s: %s", step.tool, probe_res.reason
            )
            return StepReport(
                step_id=step_id, attempt_id=attempt_id, tool_id=tool_id, status="failed"
            )
    step_dir = Path(step.directory) if step.directory else Path(workspace.directory) / step_id
    gen_store = GenerationStore(step_dir, step_id)
    staging_dir = gen_store.prepare_staging(attempt_id)
    quarantine_dir = gen_store.quarantine_root / attempt_id
    step_argv = getattr(step, "argv", None)
    if not step_argv and hasattr(step, "data"):
        step_argv = getattr(step.data, "argv", None)
    request = {
        "attempt_id": attempt_id,
        "step_id": step_id,
        "step_kind": step_id,
        "staging_dir": str(staging_dir),
        "quarantine_dir": str(quarantine_dir),
        "invocation_id": str(getattr(step, "invocation_id", "inv_01")),
        "argv": list(step_argv or ()),
    }

    prepared = adapter.prepare(request, {"upstream_generation_ids": dict(workspace_upstream)})
    prepared_upstream = prepared.metadata.get("upstream_generation_ids")
    report = adapter.execute(prepared, managed_runner)
    merged_upstream = merge_upstream_generations(
        workspace_upstream,
        prepared_upstream if isinstance(prepared_upstream, Mapping) else None,
        report.upstream_generation_ids,
    )
    if merged_upstream != dict(report.upstream_generation_ids):
        report = replace(report, upstream_generation_ids=merged_upstream)
    if report.status == "ok" and not is_in_step_worker():
        commit = gen_store.commit_generation(attempt_id, upstream_generation_ids=merged_upstream)
        return replace(
            report,
            committed_generation_id=commit.generation_id,
            committed_generation_dir=commit.generation_dir,
        )
    return report


def save_layout_image(workspace: Workspace, step: WorkspaceStep) -> bool:
    """
    Save the layout image for the given step.
    """
    image = step.output.image
    if image is None:
        return True
    if os.path.exists(image) and os.path.getsize(image) > 0:
        # Geometry snapshots already render the thumbnail; keep it.
        return True

    gds_file = step.output.gds if isinstance(step.output, EccOutput) else None
    if gds_file is None or not os.path.exists(gds_file):
        # Non-GDS steps (e.g. synthesis, preplace) have no KLayout fallback input.
        return True

    # check eda tool exist
    eda_module = load_tool(ToolName.KLAYOUT)
    if eda_module is None:
        return False

    from chipcompiler.tools.klayout_tool.runner import save_gds_image

    return save_gds_image(workspace=workspace, step=step)


def build_step_metrics(workspace: Workspace, step: WorkspaceStep) -> StepMetrics | None:
    """
    build step metrics
    """
    eda_module = load_tool(step.tool, check_dependency=checks_dependency(step.tool))
    build_metrics = getattr(eda_module, "build_step_metrics", None)
    if build_metrics is None:
        return None

    metrics = build_metrics(workspace=workspace, step=step)

    return metrics
