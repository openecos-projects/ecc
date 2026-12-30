"""Capture clock topology and timing for layout snapshots."""

import re
import shutil
from pathlib import Path
from typing import Final

from chipcompiler.data.flow.controls import clock_tree_requested
from chipcompiler.data.step.spef import spef_files
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility import JsonReadError, json_read_strict, json_write

from .eccdb_module import EccModule
from .execution.constraints import step_tcl_path
from .rcx_artifacts import read_checked_spef_header, relocated_rcx_config

CLOCK_TREE_STEPS: Final = frozenset(
    {StepEnum.POST_FLOORPLAN.value, StepEnum.CTS.value, StepEnum.FILLER.value}
)
FILLER_RC_CORNER = "TYPICAL"
FILLER_LIBERTY_CORNER = "TYP"
FILLER_TEMPERATURE_C = 25.0


class ClockTreeCaptureError(RuntimeError):
    """The filler clock analysis could not produce a snapshot."""


def clock_tree_stage_for_step(workspace: Workspace, step_name: str) -> str | None:
    if step_name in CLOCK_TREE_STEPS and clock_tree_requested(workspace):
        return step_name
    return None


def has_cts_clock_graph_api(ecc_module: object) -> bool:
    getter = getattr(ecc_module, "clock_tree_graph", None)
    native = getattr(ecc_module, "ecc", None)
    return callable(getter) and (
        native is None or callable(getattr(native, "cts_clock_graph", None))
    )


def capture_cts_clock_tree(workspace, ecc_module) -> dict | None:
    """Capture the native CTS graph while its timing context is alive."""
    if not has_cts_clock_graph_api(ecc_module):
        workspace.logger.warning(
            "Native CTS clock graph API is unavailable; geometry will keep topology only"
        )
        return None
    try:
        graph = ecc_module.clock_tree_graph()
    except Exception as exc:
        workspace.logger.warning(
            "CTS clock graph capture failed; geometry will keep topology only: %s",
            exc,
        )
        return None
    if isinstance(graph, dict) and isinstance(graph.get("clocks"), list):
        return graph
    workspace.logger.warning(
        "Native CTS clock graph API returned invalid data; geometry will keep topology only"
    )
    return None


def _config_path(workspace: Workspace, step: StepEnum) -> Path:
    configured = (workspace.config or {}).get(step.value)
    path = (
        Path(configured)
        if configured
        else workspace_config_key_path(workspace.directory, step.value)
    )
    if path is None:
        raise ClockTreeCaptureError(f"{step.value.upper()} config is not available")
    return path


def _typical_liberty(config: Path) -> list[str]:
    payload = json_read_strict(config)
    if not isinstance(payload, dict):
        raise ClockTreeCaptureError(f"STA config {config} must be a JSON object")
    entry = select_liberty_group(
        payload.get("liberty", []), FILLER_LIBERTY_CORNER, FILLER_RC_CORNER
    )
    if entry is None or float(entry["temperature"]) != FILLER_TEMPERATURE_C:
        raise ClockTreeCaptureError(f"{config} requires a TYP/TYPICAL Liberty group at 25C")
    paths = entry["path"]
    if isinstance(paths, str):
        paths = [paths]
    if not paths or any(not Path(path).is_file() for path in paths):
        raise ClockTreeCaptureError(f"Missing TYP/TYPICAL Liberty files in {config}: {paths}")
    return paths


def _typical_spef(rcx_dir: Path) -> Path:
    writer = rcx_dir / "spef_writer"
    temperature = re.escape(f"{FILLER_TEMPERATURE_C:g}")
    suffix = re.compile(rf"_{FILLER_RC_CORNER}_{temperature}(?:[.p]0+)?C[.]spef$", re.IGNORECASE)
    matches = sorted(
        path for path in spef_files(writer) if suffix.search(path.name.removesuffix(".gz"))
    )
    if len(matches) != 1:
        raise ClockTreeCaptureError(
            f"{writer} requires exactly one TYPICAL SPEF at 25C, found {matches}"
        )
    spef = matches[0]
    header = read_checked_spef_header(spef)
    if "*SPEF" not in header or "*T_UNIT" not in header:
        raise ClockTreeCaptureError(f"Invalid SPEF header or missing time unit in {spef}")
    return spef


def _extract_parasitics(workspace: Workspace, clock_dir: Path, ecc_module: EccModule) -> Path:
    rcx_dir = clock_dir / "rcx"
    source = _config_path(workspace, StepEnum.RCX)
    payload = relocated_rcx_config(source)
    corners = [
        {**corner, "temperature": [FILLER_TEMPERATURE_C]}
        for corner in payload["corners"]
        if corner["name"].upper() == FILLER_RC_CORNER
        and FILLER_TEMPERATURE_C in corner["temperature"]
    ]
    if len(corners) != 1:
        raise ClockTreeCaptureError(f"{source} requires exactly one TYPICAL RC corner at 25C")
    payload["corners"] = corners
    if rcx_dir.exists():
        shutil.rmtree(rcx_dir)
    rcx_dir.mkdir(parents=True)
    config = clock_dir / "rcx_config.json"
    payload["output"] = str(rcx_dir.resolve())
    payload["compress_spef"] = True
    if not json_write(config, payload):
        raise ClockTreeCaptureError(f"Cannot write clock-tree RCX config {config}")
    if not ecc_module.init_rcx(config=config):
        raise ClockTreeCaptureError("Filler clock-tree RCX initialization failed")
    try:
        if not ecc_module.run_rcx():
            raise ClockTreeCaptureError("Filler clock-tree RCX extraction failed")
    finally:
        ecc_module.destroy_rcx()
    return _typical_spef(rcx_dir)


def capture_filler_clock_tree(workspace: Workspace, step: EccStep, ecc_module: EccModule) -> bool:
    """Attach an iSTA clock graph using isolated TYPICAL parasitics."""
    if clock_tree_stage_for_step(workspace, step.name) != "filler":
        return False
    if step.directory is None:
        raise ClockTreeCaptureError("Filler step directory is not configured")
    try:
        config = _config_path(workspace, StepEnum.STA)
        liberty = _typical_liberty(config)
        sdc = step_tcl_path(workspace, step) or workspace.pdk.sdc
        if not sdc or not Path(sdc).is_file():
            raise ClockTreeCaptureError(f"Filler clock-tree SDC does not exist: {sdc}")
        clock_dir = Path(step.directory) / "data" / "clock_tree"
        from chipcompiler.replay.events import suspend_capture

        with suspend_capture():
            spef = _extract_parasitics(workspace, clock_dir, ecc_module)
            work_dir = clock_dir / "sta"
            if work_dir.exists():
                shutil.rmtree(work_dir)
            work_dir.mkdir()
            ecc_module.capture_sta_clock_tree(
                config,
                work_dir,
                liberty,
                sdc,
                spef,
                stage="filler",
                rc_corner=FILLER_RC_CORNER,
                liberty_corner=FILLER_LIBERTY_CORNER,
                temperature_c=FILLER_TEMPERATURE_C,
                diagnostics=[
                    f"Filler clock timing uses {spef.name} with {FILLER_LIBERTY_CORNER} Liberty"
                ],
            )
    except ClockTreeCaptureError:
        raise
    except (JsonReadError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise ClockTreeCaptureError(f"Filler clock-tree capture failed: {exc}") from exc
    return True
