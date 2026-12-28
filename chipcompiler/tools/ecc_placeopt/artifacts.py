"""Publish independent output inodes and reconstruct the worker's native database."""

import gzip
import hashlib
import shutil
import stat
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from chipcompiler.data.config_params.placeopt_governance import classify_parameter
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep, StepInput
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
from chipcompiler.params.evidence import EVIDENCE_FILE
from chipcompiler.runtime.spi.tool import StepReport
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
from .modes import PlaceOptInvocationPlan, is_no_clock_workspace
from .telemetry import PlaceOptTelemetry, parse_telemetry_file, validate_step_completion_gate

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.module import ECCToolsModule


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


def reload_and_publish_step_artifacts(
    workspace: Workspace,
    step: EccStep,
    old_ecc_module: "ECCToolsModule | None",
    *,
    telemetry: PlaceOptTelemetry | None = None,
) -> bool:
    from chipcompiler.tools.ecc import runner as ecc_runner
    from chipcompiler.tools.ecc.clock_tree import capture_cts_clock_tree

    if old_ecc_module is not None:
        old_ecc_module.close()
    reloaded = reload_step_database(workspace, step)
    if reloaded is None:
        return False
    try:
        graph = capture_cts_clock_tree(workspace, reloaded) if step.name == StepEnum.CTS else None
        if not ecc_runner.save_data(
            workspace=workspace,
            step=step,
            ecc_module=reloaded,
            feature_step=False,
            clock_tree_graph=graph,
        ):
            return False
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
    failures = validate_step_completion_gate(
        plan.step_name, telemetry, no_clock=is_no_clock_workspace(workspace)
    )
    requested = plan.effective_params["rc_provenance"]
    if not requested.get("allow_rc_fallback"):
        for corner in ("late", "early"):
            actual = telemetry.rc_provenance.get(corner, {})
            expected = requested.get(corner, {})
            mode = actual.get("mode") if isinstance(actual, dict) else actual
            if mode and expected.get("mode") and mode != expected["mode"]:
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
    if margin is not None:
        effective["hold_margin_effective_ns"] = margin
    reasons = list(telemetry.clamping_reasons)
    if margin is not None and margin != effective["hold_margin_requested_ns"] and not reasons:
        reasons.append("Native hold margin differs from requested margin")
    observations = {
        "--hold-margin": ("timing_opt.hold_margin", effective["hold_margin_effective_ns"]),
        "--min-route-layer": ("route.bottom_layer", effective.get("gpugr_bottom_routing_layer")),
        "--max-route-layer": ("route.top_layer", effective.get("gpugr_top_routing_layer")),
    }
    if any(arg.startswith("target_density=") for arg in plan.argv):
        observations["--set"] = ("place.target_density", effective["target_density"])
    records: list[dict[str, Any]] = []
    for flag, (param, value) in observations.items():
        if flag not in plan.argv:
            continue
        gov = classify_parameter(param)
        records.append(
            {
                "param": param,
                "value": value,
                "cli_flag": flag,
                "governance_class": gov.governance_class if gov else "translated",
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


def publish_outputs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: "ECCToolsModule | None",
    plan: PlaceOptInvocationPlan,
    report: StepReport,
    version: str,
) -> bool:
    telemetry = _read_telemetry(workspace, plan)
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
    if not reload_and_publish_step_artifacts(workspace, step, ecc_module, telemetry=telemetry):
        return False
    for path in outputs:
        verify_unlinked_output_file(path)
    if workspace.parameters.data.get("run_analysis", True):
        build_step_metrics(workspace, step)
        PlaceOptChecklist(workspace, step)
    return True
