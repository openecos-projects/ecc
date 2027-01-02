"""Publish independent output inodes and reconstruct the worker's native database."""

import gzip
import hashlib
import os
import shutil
import stat
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from chipcompiler.data.config_params.placeopt_governance import classify_parameter
from chipcompiler.data.config_params.placeopt_options import PLACEOPT_OPTIONS
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep, StepInput
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
from chipcompiler.params.evidence import EVIDENCE_FILE
from chipcompiler.runtime.spi.tool import StepReport
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.metrics import build_metrics_floorplan
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.geometry import read_manifest, validate_manifest
from chipcompiler.utility.file import write_text_atomic
from chipcompiler.utility.json import JsonReadError, json_read_strict, json_write
from chipcompiler.utility.path import require_path

from .checklist import PlaceOptChecklist
from .config import (
    OPTIMIZATION_CONFIG_FILE,
    STEP_CONFIG_FILE,
    analysis_path,
    write_effective_config,
    write_parameter_consumption,
)
from .metrics import build_step_metrics
from .modes import UNIFIED_MODES, PlaceOptInvocationPlan, is_no_clock_workspace
from .telemetry import PlaceOptTelemetry, parse_telemetry_file, validate_step_completion_gate

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.module import ECCToolsModule

_CLOCK_TREE_FILES: tuple[tuple[str, str], ...] = (
    ("clock_tree_meta", "geometry.clock_tree.meta.bin"),
    ("clock_tree_nodes", "geometry.clock_tree.nodes.bin"),
    ("clock_tree_edges", "geometry.clock_tree.edges.bin"),
    ("clock_tree_timing", "geometry.clock_tree.timing.bin"),
    ("clock_tree_strings", "geometry.clock_tree.strings.bin"),
)
_CLOCK_TREE_SCHEMA_VERSION = "1"


def _regular(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise ValueError(f"Expected a non-empty regular PlaceOpt file: {path}")
    return info.st_nlink


def verify_unlinked_output_file(path: Path) -> None:
    if _regular(path) != 1:
        raise ValueError(f"PlaceOpt output has a shared inode: {path}")


def materialize_isolated_outputs(
    src_def: Path, src_verilog: Path, dst_def: Path, dst_verilog: Path
) -> tuple[Path, Path]:
    """Checkpoint sources may be hardlinks. Never truncate an existing destination."""
    pending: list[tuple[Path, Path]] = []
    with ExitStack() as cleanup:
        for src, dst in ((src_def, dst_def), (src_verilog, dst_verilog)):
            _regular(src)
            dst.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=dst.parent, delete=False) as out, src.open("rb") as inp:
                tmp = Path(out.name)
                cleanup.callback(tmp.unlink, missing_ok=True)
                if dst.suffix == ".gz" and src.suffix != ".gz":
                    with gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0) as compressed:
                        shutil.copyfileobj(inp, compressed)
                elif src.suffix == ".gz" and dst.suffix != ".gz":
                    with gzip.GzipFile(fileobj=inp) as plain:
                        shutil.copyfileobj(plain, out)
                else:
                    shutil.copyfileobj(inp, out)
            verify_unlinked_output_file(tmp)
            os.chmod(tmp, 0o644)
            pending.append((tmp, dst))
        for tmp, dst in pending:
            tmp.replace(dst)
            verify_unlinked_output_file(dst)
    return dst_def, dst_verilog


def reload_step_database(workspace: Workspace, step: EccStep) -> "ECCToolsModule | None":
    from chipcompiler.tools.ecc import runner as ecc_runner

    load_step = replace(
        step,
        input=StepInput(
            def_=require_path(step.output.def_, "PlaceOpt output DEF"),
            verilog=require_path(step.output.verilog, "PlaceOpt output Verilog"),
        ),
    )
    return ecc_runner.create_db_engine(workspace, load_step)


def _copy_isolated_file(src: Path, dst: Path) -> Path:
    _regular(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        with NamedTemporaryFile(dir=dst.parent, delete=False) as out, src.open("rb") as inp:
            tmp = Path(out.name)
            cleanup.callback(tmp.unlink, missing_ok=True)
            shutil.copyfileobj(inp, out)
        verify_unlinked_output_file(tmp)
        os.chmod(tmp, 0o644)
        tmp.replace(dst)
    verify_unlinked_output_file(dst)
    return dst


def _has_native_clock_tree_files(clock_tree_dir: Path | None) -> bool:
    if clock_tree_dir is None or not clock_tree_dir.is_dir():
        return False
    return all(
        (clock_tree_dir / filename).is_file() and (clock_tree_dir / filename).stat().st_size > 0
        for _, filename in _CLOCK_TREE_FILES
    )


def _publish_clock_tree_binary(step: EccStep, clock_tree_dir: Path) -> None:
    geometry_dir = step.output.geometry
    if geometry_dir is None:
        return
    manifest_path = step.output.geometry_manifest
    if manifest_path is not None and manifest_path.is_file():
        fields = read_manifest(manifest_path)
        active_epoch = fields.get("active_epoch", "").strip()
        epoch_dir = geometry_dir / "epochs" / active_epoch if active_epoch else None
        if epoch_dir is None or not epoch_dir.is_dir():
            raise ValueError(f"Geometry manifest has invalid active_epoch: {manifest_path}")
        for key, filename in _CLOCK_TREE_FILES:
            dst = epoch_dir / filename
            _copy_isolated_file(clock_tree_dir / filename, dst)
            fields[key] = dst.relative_to(geometry_dir).as_posix()
        fields["clock_tree_schema_version"] = _CLOCK_TREE_SCHEMA_VERSION
        write_text_atomic(manifest_path, "".join(f"{k}={v}\n" for k, v in fields.items()))
        validate_manifest(manifest_path)
        return
    target_dir = geometry_dir / "clock_tree"
    for _, filename in _CLOCK_TREE_FILES:
        _copy_isolated_file(clock_tree_dir / filename, target_dir / filename)


def reload_and_publish_step_artifacts(
    workspace: Workspace,
    step: EccStep,
    old_ecc_module: "ECCToolsModule | None",
    *,
    telemetry: PlaceOptTelemetry | None = None,
    clock_tree_dir: Path | None = None,
) -> bool:
    from chipcompiler.tools.ecc import runner as ecc_runner
    from chipcompiler.tools.ecc.clock_tree import capture_cts_clock_tree

    if old_ecc_module is not None:
        old_ecc_module.close()
    reloaded = reload_step_database(workspace, step)
    if reloaded is None:
        return False
    has_native_ct = step.name == StepEnum.CTS and _has_native_clock_tree_files(clock_tree_dir)
    try:
        graph = (
            capture_cts_clock_tree(workspace, reloaded)
            if step.name == StepEnum.CTS and not has_native_ct
            else None
        )
        save_kwargs = {"skip_clock_tree": True} if has_native_ct else {}
        if not ecc_runner.save_data(
            workspace=workspace,
            step=step,
            ecc_module=reloaded,
            feature_step=False,
            clock_tree_graph=graph,
            **save_kwargs,
        ):
            return False
        if has_native_ct and clock_tree_dir is not None:
            _publish_clock_tree_binary(step, clock_tree_dir)
        elif step.name == StepEnum.CTS and step.output.geometry is not None:
            stale_ct = step.output.geometry / "clock_tree"
            if stale_ct.is_dir() and not stale_ct.is_symlink():
                shutil.rmtree(stale_ct)
        if step.name == StepEnum.PLACEMENT:
            # EarlyRouter may clear wires. Capture all final database artifacts first.
            reloaded.feature_placement_map(json_path=step.feature.map or "")
        return True
    finally:
        reloaded.close()


def _diagnostic(code: str, message: str) -> StepDiagnosticError:
    return StepDiagnosticError(StructuredStepError(code=code, message=message, kind="tool_error"))


def _read_telemetry(workspace: Workspace, plan: PlaceOptInvocationPlan) -> PlaceOptTelemetry:
    try:
        telemetry = parse_telemetry_file(plan.telemetry_path)
    except (OSError, ValueError, JsonReadError) as exc:
        raise _diagnostic("tool.protocol_violation", f"Invalid PlaceOpt telemetry: {exc}") from exc
    requested = plan.effective_params["rc_provenance"]
    allow_fallback = requested.get("allow_rc_fallback") is True
    failures = validate_step_completion_gate(
        plan.step_name,
        telemetry,
        no_clock=is_no_clock_workspace(workspace),
        allow_rc_fallback=allow_fallback,
    )
    if plan.mode in UNIFIED_MODES and not allow_fallback:
        for corner in ("late", "early"):
            actual = telemetry.rc_provenance.get(corner, {})
            expected = requested.get(corner, {})
            expected_mode = expected.get("mode") if isinstance(expected, dict) else None
            mode = actual.get("mode") if isinstance(actual, dict) else actual
            if expected_mode in {"captbl", "early_captbl", "early_res_captbl"}:
                if mode != expected_mode:
                    failures.append(f"Unauthorized {corner} RC fallback")
            elif mode and expected_mode and mode != expected_mode:
                failures.append(f"Unauthorized {corner} RC fallback")
    if failures:
        raise _diagnostic("tool.protocol_violation", "; ".join(failures))
    return telemetry


def _records(
    step: EccStep,
    plan: PlaceOptInvocationPlan,
    telemetry: PlaceOptTelemetry,
    attempt: str,
    version: str,
) -> None:
    directory = require_path(step.directory, "PlaceOpt step")
    params = directory / EVIDENCE_FILE
    if not params.is_file():
        params = (
            directory
            / "config"
            / (
                STEP_CONFIG_FILE
                if plan.mode in ("placement", "place_opt_unified", "macro_placement")
                else OPTIMIZATION_CONFIG_FILE
            )
        )
    with params.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    effective = dict(plan.effective_params)
    margin = telemetry.hold_margin_effective_ns
    effective["hold_margin_effective_ns"] = margin
    reasons = list(telemetry.clamping_reasons)
    if margin is not None and margin != effective["hold_margin_requested_ns"] and not reasons:
        reasons.append("Native hold margin differs from requested margin")
    records: list[dict[str, Any]] = []
    for option in PLACEOPT_OPTIONS:
        param, flag = option.param, option.cli_flag
        value = effective.get(option.effective_field)
        if value is None or flag not in plan.argv:
            continue
        if flag == "--set" and f"{option.effective_field}={value}" not in plan.argv:
            continue
        gov = classify_parameter(param)
        default_class = "native" if param.startswith("placeopt.") else "translated"
        records.append(
            {
                "param": param,
                "value": value,
                "cli_flag": flag,
                "governance_class": gov.governance_class if gov else default_class,
            }
        )
    write_effective_config(
        step,
        {
            "schema_version": 1,
            "mode": plan.mode.value,
            "backend": plan.backend,
            "attempt_id": attempt,
            "requested_params": json_read_strict(directory / "config" / STEP_CONFIG_FILE),
            "requested_optimization": json_read_strict(
                directory / "config" / OPTIMIZATION_CONFIG_FILE
            ),
            "effective_params": effective,
            "target_density": effective.get("target_density"),
            "hold_margin_requested_ns": effective["hold_margin_requested_ns"],
            "hold_margin_effective_ns": effective["hold_margin_effective_ns"],
            "clamping_reasons": reasons,
            "rc_provenance": effective["rc_provenance"],
            "reported_rc_provenance": telemetry.rc_provenance,
            "argv": list(plan.argv),
        },
    )
    write_parameter_consumption(
        step, attempt_id=attempt, params_sha256=digest, records=records, source_version=version
    )


def _clear_stale_routing_facts(step: EccStep) -> None:
    if step.name != StepEnum.ROUTING.value or step.feature.step is None:
        return
    if not step.feature.step.is_file():
        return
    try:
        existing = json_read_strict(step.feature.step)
    except (OSError, JsonReadError):
        return
    if isinstance(existing, dict) and StepEnum.ROUTING.value in existing:
        existing.pop(StepEnum.ROUTING.value, None)
        json_write(file_path=step.feature.step, data=existing)


def _save_outputs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: "ECCToolsModule | None",
    plan: PlaceOptInvocationPlan,
    report: StepReport,
    version: str,
) -> bool:
    telemetry = _read_telemetry(workspace, plan)
    _clear_stale_routing_facts(step)
    outputs = materialize_isolated_outputs(
        plan.raw_output_def,
        plan.raw_output_verilog,
        require_path(step.output.def_, "PlaceOpt DEF"),
        require_path(step.output.verilog, "PlaceOpt Verilog"),
    )
    _records(step, plan, telemetry, report.attempt_id, version)
    for path in (plan.telemetry_path, plan.ppa_path):
        if path.is_file() and not json_write(
            analysis_path(step, path.name), json_read_strict(path)
        ):
            raise OSError(f"Cannot publish {path.name}")
    if plan.progress_jsonl_path is not None and plan.progress_jsonl_path.is_file():
        _copy_isolated_file(
            plan.progress_jsonl_path, analysis_path(step, plan.progress_jsonl_path.name)
        )
    if not reload_and_publish_step_artifacts(
        workspace,
        step,
        ecc_module,
        telemetry=telemetry,
        clock_tree_dir=plan.clock_tree_out_dir,
    ):
        return False
    for path in outputs:
        verify_unlinked_output_file(path)
    return True


def publish_outputs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: "ECCToolsModule | None",
    plan: PlaceOptInvocationPlan,
    report: StepReport,
    version: str,
    *,
    subflow: EccSubFlow | None = None,
) -> bool:
    if subflow is not None:
        subflow.update_step(EccSubFlowEnum.save_data.value, StateEnum.Ongoing)
    saved = False
    try:
        saved = _save_outputs(workspace, step, ecc_module, plan, report, version)
    finally:
        if subflow is not None:
            finalize_save_stage(subflow, saved=saved)
    if not saved:
        return False
    if workspace.parameters.data.get("run_analysis", True):
        if step.name == StepEnum.MACRO_PLACEMENT:
            # The generic metrics entry point would create a second ECC subflow.
            build_metrics_floorplan(workspace, step)
        else:
            build_step_metrics(workspace, step, subflow=subflow)
        PlaceOptChecklist(workspace, step)
    return True
