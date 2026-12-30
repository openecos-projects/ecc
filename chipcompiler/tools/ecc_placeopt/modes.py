"""Translate a workspace step into a private native CLI invocation."""

from collections.abc import Mapping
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

from .config import (
    read_routing_config,
    step_config_path,
    step_cts_config_path,
    step_optimization_config_path,
    step_routing_config_path,
    validate_rt_thread_number,
)
from .scenarios import ScenarioInputs, wcl_setup_guard_enabled
from .utility import PlaceOptCapabilities
from .values import UINT32_MAX, bool_flag, finite_float, positive_int


class PlaceOptRunMode(StrEnum):
    PLACE_OPT_UNIFIED = "place_opt_unified"
    PLACEMENT = "placement"
    CCOPT_UNIFIED = "ccopt_unified"
    ROUTE_OPT_UNIFIED = "route_opt_unified"
    MACRO_PLACEMENT = "macro_placement"


UNIFIED_MODES = frozenset(
    {
        PlaceOptRunMode.PLACE_OPT_UNIFIED,
        PlaceOptRunMode.CCOPT_UNIFIED,
        PlaceOptRunMode.ROUTE_OPT_UNIFIED,
    }
)

CAPABILITIES = {
    StepEnum.PLACEMENT.value: "placement.global@1",
    StepEnum.MACRO_PLACEMENT.value: "placement.macro@1",
    StepEnum.CTS.value: "clock.tree@1",
    StepEnum.ROUTING.value: "routing.detailed@1",
}


def uses_timing_scenarios(step_name: str, *, no_clock: bool) -> bool:
    return step_name in (StepEnum.CTS, StepEnum.ROUTING) or (
        step_name == StepEnum.PLACEMENT and not no_clock
    )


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


def _post_gr_setup_args(inputs: ScenarioInputs, capabilities: PlaceOptCapabilities) -> list[str]:
    if not inputs.secondary_setup_libs or inputs.sdc_path is None:
        return []
    args = ["--post-gr-setup-sdc", str(inputs.sdc_path)]
    for lib in inputs.secondary_setup_libs:
        args.extend(("--post-gr-setup-lib", str(lib)))
    if inputs.secondary_setup_temp_c is not None and capabilities.supports_post_gr_setup_temp_c:
        args.extend(("--post-gr-setup-temp-c", str(inputs.secondary_setup_temp_c)))
    return args


_VALID_PHASE2_ENGINES = frozenset({"physyn", "abc", "skip", "legacy"})
_VALID_DR_MODES = frozenset({"fresh", "resident", "verified-native-gr"})
_DR_MODE_ALIASES = {"verified_native_gr": "verified-native-gr"}


def _resolve_dr_mode(native: Mapping[str, Any]) -> str:
    raw = native.get("dr_mode")
    token = "resident" if raw in (None, "") else str(raw).strip().lower()
    resolved = _DR_MODE_ALIASES.get(token, token)
    if resolved not in _VALID_DR_MODES:
        raise ValueError(
            f"invalid ecc-placeopt dr_mode {resolved!r}; expected one of {sorted(_VALID_DR_MODES)}"
        )
    return resolved


def _placement_qor_args(native: Mapping[str, Any], sta: str) -> tuple[list[str], dict[str, Any]]:
    args: list[str] = []
    effective: dict[str, Any] = {}
    if sta == "opensta":
        raw_engine = native.get("phase2_engine", "physyn")
        if raw_engine not in (None, ""):
            engine = str(raw_engine).strip().lower()
            if engine not in _VALID_PHASE2_ENGINES:
                raise ValueError(
                    f"invalid ecc-placeopt phase2_engine {engine!r}; expected one of "
                    f"{sorted(_VALID_PHASE2_ENGINES)}"
                )
            if engine != "legacy":
                args.extend(("--phase2-engine", engine))
                effective["phase2_engine"] = engine
                max_cones = positive_int(
                    native.get("phase2_max_cones", 10),
                    field_name="phase2_max_cones",
                    maximum=UINT32_MAX,
                )
                if max_cones is not None:
                    args.extend(("--phase2-max-cones", str(max_cones)))
                    effective["phase2_max_cones"] = max_cones
    two_tier_hfn = bool_flag(
        native.get("enable_two_tier_hfn", True), field_name="enable_two_tier_hfn"
    )
    args.extend(("--enable-two-tier-hfn", "1" if two_tier_hfn else "0"))
    effective["enable_two_tier_hfn"] = two_tier_hfn
    windows = positive_int(native.get("cone_opt_windows", 2), field_name="cone_opt_windows")
    if windows is not None:
        args.extend(("--cone-opt-windows", str(windows)))
        effective["cone_opt_windows"] = windows
    budget = finite_float(
        native.get("cone_opt_area_budget", 0.03), field_name="cone_opt_area_budget"
    )
    if budget is not None:
        if not (0.0 <= budget <= 0.25):
            raise ValueError(
                f"ecc-placeopt cone_opt_area_budget must be in [0, 0.25], got {budget}"
            )
        args.extend(("--cone-opt-area-budget", str(budget)))
        effective["cone_opt_area_budget"] = budget
    return args, effective


def _limit_args(
    optimization: Mapping[str, Any], native: Mapping[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    args: list[str] = []
    effective: dict[str, Any] = {}
    raw_fanout = native["max_fanout"] if "max_fanout" in native else optimization.get("max_fanout")
    max_fanout = positive_int(raw_fanout, field_name="max_fanout")
    if max_fanout is not None:
        args.extend(("--max-fanout", str(max_fanout)))
        effective["max_fanout"] = max_fanout
    raw_util = (
        native["max_utilization"]
        if "max_utilization" in native
        else optimization.get("max_utilization")
    )
    max_util = finite_float(raw_util, field_name="max_utilization")
    if max_util is not None:
        if not (0.0 < max_util <= 1.0):
            raise ValueError(f"ecc-placeopt max_utilization must be in (0, 1], got {max_util}")
        args.extend(("--max-utilization", str(max_util)))
        effective["max_utilization"] = max_util
    return args, effective


def _stage_args(
    workspace: Workspace,
    name: str,
    placement: dict,
    config: Path,
    macro_tcl: Path | None,
    *,
    no_clock: bool,
    native: Mapping[str, Any],
) -> tuple[PlaceOptRunMode, str, list[str], dict[str, Any]]:
    if name == StepEnum.PLACEMENT:
        mode = PlaceOptRunMode.PLACEMENT if no_clock else PlaceOptRunMode.PLACE_OPT_UNIFIED
        args = [] if no_clock else ["--stop-after", "legalize"]
        density = placement["target_density"]
        args.extend(("--config", str(config), "--set", f"target_density={density}"))
        return mode, "placement" if no_clock else "legalize", args, {}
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
            ],
            {},
        )
    if name == StepEnum.ROUTING:
        dr_mode = _resolve_dr_mode(native)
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
                dr_mode,
            ],
            {"dr_mode": dr_mode},
        )
    if name == StepEnum.MACRO_PLACEMENT:
        location = macro_tcl or workspace.config["macro_location"]
        args = ["--config", str(config), "--macro-tcl", str(location)]
        for key in ("macro_halo_x", "macro_halo_y"):
            if placement.get(key) is not None:
                args.extend(("--set", f"{key}={placement[key]}"))
        return PlaceOptRunMode.MACRO_PLACEMENT, "macro_placement", args, {}
    raise ValueError(f"Unsupported PlaceOpt step {name}")


def _cts_config_path(workspace: Workspace, step: EccStep) -> Path | None:
    if step.directory is not None:
        path = step_cts_config_path(workspace, step)
        if path.is_file():
            return path
    return workspace.config.get(StepEnum.CTS.value)


def _rt_config_path(workspace: Workspace, step: EccStep) -> Path | None:
    if step.directory is not None:
        path = step_routing_config_path(workspace, step)
        if path.is_file():
            return path
    return workspace.config.get(StepEnum.ROUTING.value)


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
    raw_native = optimization.get("placeopt")
    if raw_native is not None and not isinstance(raw_native, Mapping):
        raise ValueError("optimization placeopt section must be an object")
    native: Mapping[str, Any] = raw_native or {}
    no_clock = is_no_clock_workspace(workspace)
    name = step.name
    mode, terminal, stage_args, stage_effective = _stage_args(
        workspace, name, placement, config, macro_tcl, no_clock=no_clock, native=native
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

        cts_config = require_path(_cts_config_path(workspace, step), "PlaceOpt CTS config")
        stage_args.extend(
            ("--cts-config", str(cts_config), "--cts-work-dir", str(scratch / "cts_work"))
        )
        if clock_tree_stage_for_step(workspace, name) is not None:
            clock_tree_out_dir = scratch / "clock_tree"
    threads = thread_budget(default=int(placement.get("num_threads", 8)))
    rt_threads = threads
    if mode in (PlaceOptRunMode.PLACE_OPT_UNIFIED, PlaceOptRunMode.ROUTE_OPT_UNIFIED):
        rt_config = _rt_config_path(workspace, step)
        if name == StepEnum.ROUTING:
            rt_config = require_path(rt_config, "PlaceOpt routing config")
        if rt_config is not None:
            stage_args.extend(("--rt-config", str(rt_config)))
            if rt_config.is_file():
                rt = read_routing_config(rt_config)["RT"]
                count = validate_rt_thread_number(rt.get("-thread_number"))
                if name == StepEnum.ROUTING and count is not None:
                    rt_threads = thread_budget(default=count)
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
        "--sta-backend",
        sta,
        "--sta-threads",
        str(threads),
        "--rt-threads",
        str(rt_threads),
    ]
    extra_effective: dict[str, Any] = dict(stage_effective)
    if mode in UNIFIED_MODES:
        args.extend(_scenario_args(scenarios))
        if scenarios.late_captbl or scenarios.early_captbl or scenarios.early_res_captbl:
            strict_captbl = "0" if scenarios.rc_provenance.get("allow_rc_fallback") else "1"
            args.extend(("--strict-captbl", strict_captbl))
        limit_flags, limit_effective = _limit_args(optimization, native)
        args.extend(limit_flags)
        extra_effective.update(limit_effective)
    if mode == PlaceOptRunMode.PLACE_OPT_UNIFIED:
        qor_flags, qor_effective = _placement_qor_args(native, sta)
        args.extend(qor_flags)
        extra_effective.update(qor_effective)
    if mode == PlaceOptRunMode.ROUTE_OPT_UNIFIED:
        enable_wcl_setup_guard = wcl_setup_guard_enabled(native)
        extra_effective["enable_wcl_setup_guard"] = enable_wcl_setup_guard
        if enable_wcl_setup_guard and sta == "opensta":
            args.extend(_post_gr_setup_args(scenarios, capabilities))
    if progress_jsonl is not None:
        args.extend(("--progress-jsonl", str(progress_jsonl)))
    if clock_tree_out_dir is not None:
        args.extend(("--clock-tree-out-dir", str(clock_tree_out_dir)))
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
            **extra_effective,
            "num_threads": threads,
            "sta_backend": sta,
            "hold_margin_requested_ns": scenarios.hold_margin_ns,
            "hold_margin_effective_ns": None,
            "rc_provenance": scenarios.rc_provenance,
        },
    )
