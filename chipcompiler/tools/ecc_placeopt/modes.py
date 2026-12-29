"""Translate a workspace step into a private native CLI invocation."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from chipcompiler.data.flow.selection import resolve_no_clock
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility.json import json_read_strict
from chipcompiler.utility.path import require_path
from chipcompiler.utility.threads import thread_budget

from .config import step_config_path, step_optimization_config_path
from .scenarios import ScenarioInputs
from .utility import PlaceOptCapabilities


class PlaceOptRunMode(StrEnum):
    PLACE_OPT_UNIFIED = "place_opt_unified"
    PLACEMENT = "placement"
    CCOPT_UNIFIED = "ccopt_unified"
    ROUTE_OPT_UNIFIED = "route_opt_unified"
    MACRO_PLACEMENT = "macro_placement"


CAPABILITIES = {
    StepEnum.PLACEMENT.value: "placement.global@1",
    StepEnum.MACRO_PLACEMENT.value: "placement.macro@1",
    StepEnum.CTS.value: "clock.tree@1",
    StepEnum.ROUTING.value: "routing.detailed@1",
}


def is_no_clock_workspace(workspace: Workspace) -> bool:
    params = workspace.parameters.data
    materials = params if "clock" in params or "clock_port" in params else None
    return resolve_no_clock(params.get("_flow", params), materials=materials).enabled


@dataclass(frozen=True)
class PlaceOptInvocationPlan:
    step_name: str
    mode: PlaceOptRunMode
    capability: str
    argv: tuple[str, ...]
    cpu_fallback_argv: tuple[str, ...]
    backend: str
    expected_terminal_stage: str
    scratch_dir: Path
    raw_output_def: Path
    raw_output_verilog: Path
    telemetry_path: Path
    ppa_path: Path
    effective_params: dict[str, Any]
    use_native_ecc_router: bool = False
    progress_jsonl_path: Path | None = None
    clock_tree_out_dir: Path | None = None


def _scenario_args(inputs: ScenarioInputs) -> list[str]:
    args: list[str] = []
    for flag, items in (
        ("--lib", inputs.setup_libs),
        ("--min-lib", inputs.min_libs),
        ("--dont-use", inputs.dont_use),
    ):
        for item in items:
            args.extend((flag, str(item)))
    for flag, value in (
        ("--sdc", inputs.sdc_path),
        ("--captbl", inputs.late_captbl),
        ("--early-captbl", inputs.early_captbl),
        ("--early-res-captbl", inputs.early_res_captbl),
        ("--late-temp-c", inputs.late_temp_c),
        ("--early-temp-c", inputs.early_temp_c),
        ("--hold-margin", inputs.hold_margin_ns),
    ):
        if value is not None:
            args.extend((flag, str(value)))
    return args


def _stage_args(
    workspace: Workspace,
    name: str,
    placement: dict,
    config: Path,
    macro_tcl: Path | None,
    *,
    no_clock: bool,
) -> tuple[PlaceOptRunMode, str, list[str]]:
    if name == StepEnum.PLACEMENT:
        mode = PlaceOptRunMode.PLACEMENT if no_clock else PlaceOptRunMode.PLACE_OPT_UNIFIED
        args = [] if no_clock else ["--stop-after", "legalize"]
        density = placement["target_density"]
        args.extend(("--config", str(config), "--set", f"target_density={density}"))
        return mode, "placement" if no_clock else "legalize", args
    if name == StepEnum.CTS:
        return (
            PlaceOptRunMode.CCOPT_UNIFIED,
            "post_cts",
            [
                "--resume-from",
                "cts",
                "--stop-after",
                "post_cts",
                "--enable-post-cts-opt",
                "1",
                "--cts-config",
                str(workspace.config[name]),
            ],
        )
    if name == StepEnum.ROUTING:
        return (
            PlaceOptRunMode.ROUTE_OPT_UNIFIED,
            "detailed_route",
            [
                "--resume-from",
                "global_route",
                "--stop-after",
                "detailed_route",
                "--enable-detailed-route",
                "1",
                "--dr-mode",
                "fresh",
                "--rt-config",
                str(workspace.config[name]),
            ],
        )
    if name == StepEnum.MACRO_PLACEMENT:
        location = macro_tcl or workspace.config["macro_location"]
        args = ["--config", str(config), "--macro-tcl", str(location)]
        for key in ("macro_halo_x", "macro_halo_y"):
            if placement.get(key) is not None:
                args.extend(("--set", f"{key}={placement[key]}"))
        return PlaceOptRunMode.MACRO_PLACEMENT, "macro_placement", args
    raise ValueError(f"Unsupported PlaceOpt step {name}")


def build_invocation_plan(
    workspace: Workspace,
    step: EccStep,
    *,
    binary: str | Path,
    placement_config: Path | dict[str, Any],
    optimization_config: Path | dict[str, Any],
    scenarios: ScenarioInputs,
    capabilities: PlaceOptCapabilities,
    macro_tcl: Path | None = None,
) -> PlaceOptInvocationPlan:
    config = (
        placement_config
        if isinstance(placement_config, Path)
        else step_config_path(workspace, step)
    )
    opt = (
        optimization_config
        if isinstance(optimization_config, Path)
        else step_optimization_config_path(workspace, step)
    )
    placement = json_read_strict(config) if isinstance(placement_config, Path) else placement_config
    optimization = (
        json_read_strict(opt) if isinstance(optimization_config, Path) else optimization_config
    )
    native = optimization.get("placeopt", {})
    no_clock = is_no_clock_workspace(workspace)
    name = step.name
    mode, terminal, stage_args = _stage_args(
        workspace, name, placement, config, macro_tcl, no_clock=no_clock
    )
    native_router = name == StepEnum.ROUTING and no_clock and not capabilities.supports_clock_policy
    gpu = name in (StepEnum.PLACEMENT, StepEnum.MACRO_PLACEMENT) and placement.get("gpu") == 1
    backend = "gpu" if gpu else "cpu"
    scratch = (
        require_path(step.directory, "PlaceOpt step").absolute() / "data" / uuid4().hex / backend
    )
    out_def, out_v = scratch / "out.def", scratch / "out.v"
    telemetry, ppa = scratch / "telemetry.json", scratch / "ppa.json"
    progress_jsonl = scratch / "progress.jsonl" if capabilities.supports_progress_jsonl else None
    clock_tree_out_dir: Path | None = None
    if name == StepEnum.CTS:
        from chipcompiler.tools.ecc.clock_tree import clock_tree_stage_for_step

        if clock_tree_stage_for_step(workspace, name) is not None:
            clock_tree_out_dir = scratch / "clock_tree"
    threads = thread_budget(default=int(placement.get("num_threads", 8)))
    available_backends = capabilities.sta_backends
    requested_sta = native.get("sta_backend")
    if requested_sta in (None, "", "auto"):
        sta = (
            "opensta"
            if capabilities.opensta_linked and "opensta" in available_backends
            else available_backends[0]
        )
    else:
        sta = str(requested_sta)
        if available_backends and sta not in available_backends:
            raise ValueError(
                f"PlaceOpt STA backend '{sta}' is not supported by the active "
                f"ecc-placeopt runtime (available: {', '.join(available_backends)})"
            )
    args = [
        str(binary),
        "--mode",
        mode.value,
        *stage_args,
        "--db-config",
        str(workspace.config["db"]),
        "--def",
        str(require_path(step.input.def_, "PlaceOpt input DEF")),
        "--design",
        workspace.design.top_module or workspace.design.name,
        "--output-def",
        str(out_def),
        "--output-verilog",
        str(out_v),
        "--result-dir",
        str(scratch / "result"),
        "--telemetry-json",
        str(telemetry),
        "--ppa",
        str(ppa),
        "--sizer-config",
        str(opt),
        *_scenario_args(scenarios),
        "--sta-backend",
        sta,
        "--sta-threads",
        str(threads),
        "--rt-threads",
        str(threads),
    ]
    if progress_jsonl is not None:
        args.extend(("--progress-jsonl", str(progress_jsonl)))
    if clock_tree_out_dir is not None:
        args.extend(("--clock-tree-out-dir", str(clock_tree_out_dir)))
    if scenarios.late_captbl or scenarios.early_captbl or scenarios.early_res_captbl:
        strict_captbl = "0" if scenarios.rc_provenance.get("allow_rc_fallback") else "1"
        args.extend(("--strict-captbl", strict_captbl))
    rc_mode = optimization.get("hold_stage", {}).get("rc_mode")
    if rc_mode and name in (StepEnum.CTS, StepEnum.ROUTING):
        args.extend(("--timing-rc-mode", "gr" if rc_mode == "global_routing" else "placement"))
    if no_clock and capabilities.supports_clock_policy:
        args.extend(("--clock-policy", "none"))
    for side, flag in (("bottom", "--min-route-layer"), ("top", "--max-route-layer")):
        if layer := placement.get(f"gpugr_{side}_routing_layer"):
            args.extend((flag, str(layer)))
    return PlaceOptInvocationPlan(
        step_name=name,
        mode=mode,
        capability=CAPABILITIES[name],
        argv=() if native_router else tuple(args),
        cpu_fallback_argv=(*args, "--set", "gpu=0") if gpu else (),
        backend=backend,
        use_native_ecc_router=native_router,
        expected_terminal_stage=terminal,
        scratch_dir=scratch,
        raw_output_def=out_def,
        raw_output_verilog=out_v,
        telemetry_path=telemetry,
        ppa_path=ppa,
        progress_jsonl_path=progress_jsonl,
        clock_tree_out_dir=clock_tree_out_dir,
        effective_params={
            **placement,
            "num_threads": threads,
            "sta_backend": sta,
            "hold_margin_requested_ns": scenarios.hold_margin_ns,
            "hold_margin_effective_ns": scenarios.hold_margin_ns,
            "rc_provenance": scenarios.rc_provenance,
        },
    )
