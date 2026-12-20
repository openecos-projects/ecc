#!/usr/bin/env python
import os
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import KeplerFormalStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.kepler_formal.feature_summary import read_log, write_feature_summary
from chipcompiler.tools.kepler_formal.subflow import KeplerFormalSubFlow
from chipcompiler.tools.kepler_formal.utility import get_kepler_formal_runtime
from chipcompiler.tools.lec_result import write_step_result
from chipcompiler.utility.path import MissingPathError, require_path

# kepler-formal LEC exits 0 whether the designs are equivalent or not; the
# verdict only appears in its stdout. Positive evidence is required for a
# proven result, mirroring how the upstream MCP wrapper classifies runs. SEC
# (lec@synthesis) under its default dual-rail encoding words a proof as
# "No binary-defined difference was found."
_PROVEN_MARKERS = ("No difference was found.", "No binary-defined difference was found.")
_DIFFERENCE_MARKER = "Difference was found."


def _unidentified_rtl(workspace: Workspace, step: KeplerFormalStep) -> str:
    """Why the files an RTL golden reads cannot be identified; "" when they can."""
    from chipcompiler.tools.kepler_formal.builder import golden_kind
    from chipcompiler.utility.rtl_inputs import rtl_input_files

    kind = golden_kind(workspace, step)
    if kind == "netlist":
        return ""
    try:
        rtl_input_files(str(step.input.golden_verilog), filelist=kind == "rtl_filelist")
    except (OSError, ValueError) as exc:
        return f"cannot identify the files the RTL reads: {exc}"
    return ""


def _write_equiv_status(step: KeplerFormalStep, miter: str) -> bool:
    try:
        target = require_path(step.report.equiv_status, "equivalence status")
    except MissingPathError:
        return False
    verdict_lines = [line.strip() for line in miter.splitlines() if "Circuits are" in line]
    target.write_text("\n".join(verdict_lines) + "\n", encoding="utf-8")
    return True


def _write_status_report(step: KeplerFormalStep, *, proven: bool, reason: str) -> bool:
    from chipcompiler.tools.kepler_formal.builder import checks_rtl

    check = "SEC of the RTL and the netlist" if checks_rtl(step) else "LEC"
    if proven:
        message = f"kepler-formal {check} completed with proven equivalence."
    else:
        message = f"kepler-formal {check} did not prove equivalence: {reason}"
    try:
        target = require_path(step.report.status, "status report")
    except MissingPathError:
        return False
    target.write_text(message + "\n", encoding="utf-8")
    return True


def _classify(
    log_text: str, returncode: int, *, argv: tuple[str, ...] = ()
) -> tuple[StateEnum, bool, str]:
    """Classify a finished kepler-formal run via the unified ECC-side extractor (P1-N07).

    Returns `(step_state, proven, reason)` — keeping `Exported` (--dump-only) strictly
    separate from `proven=True` (`Equivalent`) so exported collateral is never reported as proven.
    """
    from chipcompiler.tools.kepler_formal.extractor import classify_kepler_formal_output

    cls = classify_kepler_formal_output(log_text, returncode, argv=argv)
    if cls.verdict == "Equivalent":
        return StateEnum.Success, True, ""
    if cls.verdict == "Exported":
        return StateEnum.Success, False, cls.reason
    return StateEnum.Imcomplete, False, cls.reason


def _prepare_compare_netlists(workspace: Workspace, step: KeplerFormalStep) -> tuple[Path, Path]:
    """Materialize kepler-formal-readable copies of the golden/gate netlists.

    An RTL golden (lec@synthesis) is read as is. Digests in the result
    contract keep using the original inputs; the YAML is regenerated against
    these prepared paths right before execution.
    """
    from chipcompiler.tools.kepler_formal.builder import checks_rtl, write_step_config
    from chipcompiler.tools.kepler_formal.netlist_prep import (
        liberty_supply_pins,
        physical_cell_names,
        pinless_overlay_names,
        prepare_netlist,
    )

    pdk = getattr(workspace, "pdk", None)
    pinless_overlays = pinless_overlay_names(pdk)
    physical_cells = physical_cell_names(pdk) - pinless_overlays
    supply_pins = liberty_supply_pins(getattr(pdk, "libs", None))
    data_dir = (
        Path(step.data.dir) if step.data.dir else require_path(step.directory, "step directory")
    )

    golden_source = require_path(step.input.golden_verilog, "golden netlist")
    golden = (
        golden_source
        if checks_rtl(step)
        else prepare_netlist(
            golden_source,
            data_dir / "golden_compare.v",
            physical_cells,
            supply_pins,
            empty_port_only_cells=pinless_overlays,
        )
    )
    gate = prepare_netlist(
        require_path(step.input.gate_verilog, "gate netlist"),
        data_dir / "gate_compare.v",
        physical_cells,
        supply_pins,
        empty_port_only_cells=pinless_overlays,
    )
    write_step_config(workspace, step, golden_verilog=golden, gate_verilog=gate)
    return golden, gate


def _prepare_inputs(workspace: Workspace, step: KeplerFormalStep) -> str:
    for label, path in (
        ("golden netlist", step.input.golden_verilog),
        ("gate netlist", step.input.gate_verilog),
    ):
        if not path or not path.is_file():
            return f"missing {label}: {path}"
    if reason := _unidentified_rtl(workspace, step):
        return reason
    try:
        _prepare_compare_netlists(workspace, step)
    except (OSError, MissingPathError) as exc:
        return f"preparing netlists failed: {exc}"
    return ""


def _child_peak_mb() -> float | None:
    # The one-shot step worker launches a single solver child.
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    except (ImportError, OSError):
        return None
    return peak / (1024**2 if sys.platform == "darwin" else 1024) if peak else None


@dataclass(frozen=True)
class _Run:
    state: StateEnum
    proven: bool
    reason: str
    runtime_seconds: float = 0.0
    peak_memory_mb: float | None = None
    miter: str = ""


def _execute(workspace: Workspace, step: KeplerFormalStep) -> _Run:
    from chipcompiler.replay.capture import ENV_KEYS, anchor_native_capture
    from chipcompiler.replay.log import open_step_log

    log_path = require_path(step.log.file, "LEC log")
    cmd, env = get_kepler_formal_runtime()
    reason = _prepare_inputs(workspace, step) if cmd else "kepler-formal is not available"
    if reason:
        with open_step_log(log_path, encoding="utf-8") as log_file:
            log_file.write(f"Error: {reason}\n")
        return _Run(state=StateEnum.Invalid, proven=False, reason=reason)

    env = {k: v for k, v in env.items() if not k.startswith("ECC_REPLAY_")}
    anchor_native_capture()
    if os.environ.get("ECC_REPLAY_CAPTURE_DIR"):
        env.update({key: os.environ[key] for key in ENV_KEYS if key in os.environ})
    run_argv = list(cmd) + ["--config", str(require_path(step.data.config, "LEC config"))]
    started = perf_counter()
    from chipcompiler.runtime.protocol.invocation import InvocationSpec
    from chipcompiler.runtime.protocol.termination import (
        get_active_attempt_id,
        record_child_termination,
    )
    from chipcompiler.runtime.spi.tool import get_active_managed_runner

    active_runner = get_active_managed_runner()
    step_dir = require_path(step.directory, "step directory")
    try:
        if active_runner is not None:
            attempt_id = str(
                get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step.name}"
            )
            spec = InvocationSpec(
                argv=tuple(run_argv),
                cwd=Path(step_dir),
                env=env,
                inherit_env=False,
                step_id=str(getattr(step, "name", "post_route_lec")),
                step_kind="lec",
                capability="verification.lec@1",
                tool_id="kepler_formal",
                tool_version="unknown",
                attempt_id=attempt_id,
                invocation_id="kepler_formal_main",
                log_dir=log_path.parent,
            )
            inv_report = active_runner.invoke(spec)
            combined_parts: list[str] = []
            for src in (inv_report.stdout_log_path, inv_report.stderr_log_path):
                if src and src.is_file():
                    text = src.read_text(encoding="utf-8", errors="replace")
                    if text:
                        combined_parts.append(text)
            with open_step_log(log_path, encoding="utf-8") as log_file:
                if combined_parts:
                    log_file.write("\n".join(combined_parts))
            raw_rc = (
                inv_report.raw_returncode
                if inv_report.raw_returncode is not None
                else (-inv_report.signal_number if inv_report.signal_number is not None else 1)
            )
            process = subprocess.CompletedProcess(run_argv, raw_rc)
            term_rec = (
                inv_report.termination_record
                if isinstance(inv_report.termination_record, dict)
                else {}
            )
            record_child_termination(
                {
                    "attempt_id": attempt_id,
                    "invocation_id": "kepler_formal_main",
                    "tool_id": "kepler_formal",
                    "raw_returncode": raw_rc,
                    "signal_number": inv_report.signal_number
                    if inv_report.signal_number is not None
                    else (-raw_rc if raw_rc < 0 else None),
                    "timed_out": inv_report.timed_out,
                    "stop_events": list(term_rec.get("stop_events") or []),
                    "effective_stop_event_id": term_rec.get("effective_stop_event_id"),
                    "tool_result_status": inv_report.tool_result_status,
                }
            )
        else:
            with open_step_log(log_path, encoding="utf-8") as log_file:
                process = subprocess.run(
                    run_argv,
                    cwd=str(step_dir),
                    env=env,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                )
            record_child_termination(
                {
                    "attempt_id": str(
                        get_active_attempt_id()
                        or os.environ.get("ECOS_ATTEMPT_ID")
                        or f"att_{step.name}"
                    ),
                    "invocation_id": "kepler_formal_main",
                    "tool_id": "kepler_formal",
                    "raw_returncode": process.returncode,
                    "signal_number": (-process.returncode if process.returncode < 0 else None),
                }
            )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        elapsed = perf_counter() - started
        with suppress(OSError), log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(f"Error running kepler-formal LEC: {exc}\n")
        return _Run(
            state=StateEnum.Imcomplete,
            proven=False,
            reason=f"execution error: {exc}",
            runtime_seconds=elapsed,
        )

    elapsed = perf_counter() - started
    state, proven, reason = _classify(read_log(log_path), process.returncode, argv=tuple(run_argv))
    # An appended log can contain complete verdicts from earlier attempts.
    miter = read_log(step.report.miter_log).rpartition("MiterStrategy::run starting")[2]
    return _Run(state, proven, reason, elapsed, _child_peak_mb(), miter)


def run_step(workspace: Workspace, step: KeplerFormalStep, ecc_module=None) -> bool:
    from chipcompiler.tools.kepler_formal.builder import golden_kind

    sub_flow = KeplerFormalSubFlow(workspace=workspace, workspace_step=step)
    run = _execute(workspace, step)
    state, proven, reason = run.state, run.proven, run.reason
    if not _write_equiv_status(step, run.miter):
        state, proven, reason = StateEnum.Imcomplete, False, "missing equivalence status path"
    if not _write_status_report(step, proven=proven, reason=reason):
        state, proven = StateEnum.Imcomplete, False
    result = write_step_result(step, proven=proven, golden_kind=golden_kind(workspace, step))
    if not write_feature_summary(
        step, result, run.miter, state, run.runtime_seconds, run.peak_memory_mb
    ):
        state = StateEnum.Imcomplete
    sub_flow.update_step(step_name="run lec", state=state)
    if state == StateEnum.Success:
        sub_flow.update_step(step_name="analysis", state=state)
    return state == StateEnum.Success
