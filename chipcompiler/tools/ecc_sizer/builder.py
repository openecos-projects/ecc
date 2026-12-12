import math
import shutil
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.data import EccStep, SkippableStepEnum, StepEnum, Workspace
from chipcompiler.data.step import new_step_directory
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc.timing_constraints import step_tcl_path
from chipcompiler.utility import JsonReadError, json_read, json_read_strict

from .utility import find_sizer_root

SIZER_STAGING_DEF_NAME = "sizer.def.gz"
SIZER_STAGING_VERILOG_NAME = "sizer.v.gz"
SIZER_SETUP_STAGING_DEF_NAME = "sizer_setup.def.gz"
SIZER_SETUP_STAGING_VERILOG_NAME = "sizer_setup.v.gz"
SIZER_HOLD_ENV_NAME = "hold.env_file"
SIZER_HOLD_CMD_NAME = "hold.cmd_file"
SIZER_HOLD_RC_NAME = "hold.rc_file"
SIZER_SETUP_RC_NAME = "setup.rc_file"


def step_shape(
    workspace: Workspace,
    step_name: str,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Canonical sizer step directory and default outputs.

    Dependency-free (no rosettakit import at module scope of this module's
    callers) so deferred creation and selected creation share one shape.
    """
    step_directory = step_directory or Path(workspace.directory) / new_step_directory(
        step_name, "sizer"
    )
    if output_def is None:
        output_def = step_directory / "output" / f"{workspace.design.name}_{step_name}.def.gz"
    if output_verilog is None:
        output_verilog = step_directory / "output" / f"{workspace.design.name}_{step_name}.v.gz"
    return step_directory, output_def, output_verilog


def deferred_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> EccStep:
    """Path-only sizer step for deferred creation (no config files)."""
    step_directory, output_def, output_verilog = step_shape(
        workspace, step_name, output_def, output_verilog, step_directory=step_directory
    )
    return ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        tool="sizer",
        step_directory=step_directory,
    )


def build_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> EccStep:
    step_directory, output_def, output_verilog = step_shape(
        workspace, step_name, output_def, output_verilog, step_directory=step_directory
    )

    step = ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        tool="sizer",
        step_directory=step_directory,
    )
    script_dir = step.script.dir or step_directory / "script"
    step.script.sizer_env = script_dir / f"{workspace.design.name}.env_file"
    step.script.sizer_cmd = script_dir / f"{workspace.design.name}.cmd_file"
    if step_name == StepEnum.PREPLACE.value:
        step.output.db = None
    step.script.sizer_hold_env = script_dir / SIZER_HOLD_ENV_NAME
    step.script.sizer_hold_cmd = script_dir / SIZER_HOLD_CMD_NAME
    return step


def build_step_space(step: EccStep) -> None:
    ecc_builder.build_step_space(step)


def build_sub_flow(workspace: Workspace, workspace_step: EccStep) -> None:
    from .subflow import SizerSubFlow

    subflow = SizerSubFlow(workspace=workspace, workspace_step=workspace_step)
    subflow.build_sub_flow()


def build_checklist(workspace: Workspace, workspace_step: EccStep) -> None:
    from .checklist import SizerChecklist

    checklist = SizerChecklist(workspace=workspace, workspace_step=workspace_step)
    checklist.build_checklist()


def _copy_or_seed_template(template: Path | None, target: Path, fallback: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if template and template.exists():
        shutil.copy2(template, target)
        return

    with target.open("w", encoding="utf-8") as file:
        file.write(fallback)


def _append_text(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(text)


def _sizer_env_template() -> Path | None:
    sizer_root = find_sizer_root()
    if sizer_root is None:
        return None

    submit_dir = sizer_root / "submit"
    return submit_dir / "env_base_file"


def _tech_text(
    workspace: Workspace,
    libs: Sequence[Path] | None = None,
    min_libs: Sequence[Path] = (),
) -> str:
    sizer_root = find_sizer_root()
    from rosettakit import cmdfile

    env = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)
    env.option("lef", workspace.pdk.tech, value_type=cmdfile.ValueType.PATH, omit_empty=True)
    env.options("lef", workspace.pdk.lefs, value_type=cmdfile.ValueType.PATH)
    env.options(
        "lib",
        workspace.pdk.libs if libs is None else libs,
        value_type=cmdfile.ValueType.PATH,
    )
    if min_libs:
        env.options("minlib", min_libs, value_type=cmdfile.ValueType.PATH)

    if sizer_root is not None:
        tcl_path = sizer_root / "src" / "sizer_os.tcl"
        env.option("tclFile", str(tcl_path), value_type=cmdfile.ValueType.PATH)
    return env.build()


def _append_route_layer_options(command, workspace: Workspace) -> None:
    from chipcompiler.params import lookup_schema, workspace_param_value

    layers: list[str] = []
    for param in ("route.bottom_layer", "route.top_layer"):
        schema = lookup_schema(param)
        route_config = workspace.config.get(StepEnum.ROUTING.value)
        if schema is None or route_config is None or not Path(route_config).is_file():
            layers.append("")
            continue
        value = workspace_param_value(workspace, schema)
        layers.append(value if isinstance(value, str) else "")
    bottom, top = layers

    if bottom:
        command.option("min_route_layer", bottom)
    if top:
        command.option("max_route_layer", top)


def _placement_wire_rc(workspace: Workspace) -> tuple[str, float, float] | None:
    """Read the optional placement wire RC pair from the hold-stage config."""
    sizer_config = workspace.config.get("sizer")
    if not sizer_config or not Path(sizer_config).is_file():
        return None

    config = json_read(sizer_config)
    hold_stage = config.get("hold_stage", config)
    if not isinstance(hold_stage, dict):
        raise ValueError("sizer hold_stage must be an object")
    config = hold_stage
    placement_config = config.get("placement_wire_rc", config)
    if not isinstance(placement_config, dict):
        raise ValueError("sizer hold_stage placement_wire_rc must be an object")
    config = placement_config
    corner = str(config.get("corner", config.get("placement_wire_rc_corner", ""))).strip()
    resistance = config.get(
        "resistance_ohm_per_um", config.get("placement_wire_resistance_ohm_per_um")
    )
    capacitance = config.get(
        "capacitance_pf_per_um", config.get("placement_wire_capacitance_pf_per_um")
    )
    if resistance is None and capacitance is None:
        return None
    if resistance is None or capacitance is None:
        raise ValueError(
            "sizer placement wire resistance and capacitance must be configured together"
        )
    if not corner:
        raise ValueError("sizer placement wire RC corner must be non-empty")
    try:
        resistance = float(resistance)
        capacitance = float(capacitance)
    except (TypeError, ValueError) as error:
        raise ValueError("sizer placement wire RC values must be numeric") from error
    if not math.isfinite(resistance) or resistance <= 0:
        raise ValueError("sizer placement wire resistance must be positive and finite")
    if not math.isfinite(capacitance) or capacitance <= 0:
        raise ValueError("sizer placement wire capacitance must be positive and finite")
    return corner, resistance, capacitance


def _append_placement_wire_rc_options(command, workspace: Workspace) -> None:
    placement_wire_rc = _placement_wire_rc(workspace)
    if placement_wire_rc is None:
        return
    corner, resistance, capacitance = placement_wire_rc
    command.option("placement_wire_rc_corner", corner)
    command.option("placement_wire_resistance_ohm_per_um", resistance)
    command.option("placement_wire_capacitance_pf_per_um", capacitance)


def _hold_stage_config(workspace: Workspace) -> dict:
    sizer_config = workspace.config.get("sizer")
    if not sizer_config or not Path(sizer_config).is_file():
        return {}
    config = json_read(sizer_config)
    hold_stage = config.get("hold_stage", config)
    if not isinstance(hold_stage, dict):
        raise ValueError("sizer hold_stage must be an object")
    return hold_stage


def _hold_rc_mode(workspace: Workspace) -> str:
    config = _hold_stage_config(workspace)
    default_mode = "global_routing" if "global_routing_rc" in config else "placement"
    mode = str(config.get("rc_mode", default_mode)).strip()
    if mode not in ("global_routing", "placement"):
        raise ValueError("sizer hold_stage rc_mode must be global_routing or placement")
    return mode


def _setup_stage_config(workspace: Workspace) -> dict:
    config_path = workspace.config.get("sizer")
    if not config_path:
        return {}
    config = json_read_strict(config_path)
    if not isinstance(config, dict):
        raise JsonReadError(f"Sizer config must be an object: {config_path}")
    setup_stage = config.get("setup_stage", {})
    if not isinstance(setup_stage, dict):
        raise ValueError("sizer setup_stage must be an object")
    return setup_stage


def _setup_polish_enabled(workspace: Workspace) -> bool:
    setup_stage = _setup_stage_config(workspace)
    return bool(setup_stage.get("post_gr_polish", False))


def _gr_engine(workspace: Workspace) -> str:
    config_path = workspace.config.get("sizer")
    if not config_path:
        return "ecc"
    config = json_read_strict(config_path)
    if not isinstance(config, dict):
        raise JsonReadError(f"Sizer config must be an object: {config_path}")
    engine = str(config.get("gr_engine", "ecc") or "ecc").strip().lower()
    if engine not in ("ecc", "openroad"):
        raise ValueError(f"Unsupported sizer gr_engine: {engine!r}")
    return engine


def _validate_global_routing_rc(raw: object, *, label: str) -> tuple[str, dict, dict]:
    if not isinstance(raw, dict):
        raise ValueError(f"sizer {label} global_routing_rc must be an object")
    corner = str(raw.get("corner", "")).strip()
    layers = raw.get("layers", {})
    vias = raw.get("vias", {})
    if not corner or not isinstance(layers, dict) or not isinstance(vias, dict):
        raise ValueError("sizer global_routing_rc requires corner, layers and vias")
    if not layers:
        raise ValueError("sizer global_routing_rc.layers must not be empty")
    for name, value in layers.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("sizer global_routing_rc layer entries must be objects")
        try:
            resistance = float(value["resistance_ohm_per_um"])
            capacitance = float(value["capacitance_pf_per_um"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid RC values for global routing layer {name}") from error
        if not math.isfinite(resistance) or resistance <= 0:
            raise ValueError(f"global routing layer {name} resistance must be positive")
        if not math.isfinite(capacitance) or capacitance <= 0:
            raise ValueError(f"global routing layer {name} capacitance must be positive")
    for name, value in vias.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("sizer global_routing_rc via entries must be objects")
        try:
            resistance = float(value["resistance_ohm"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid RC value for global routing via {name}") from error
        if not math.isfinite(resistance) or resistance <= 0:
            raise ValueError(f"global routing via {name} resistance must be positive")
    return corner, layers, vias


def _global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict]:
    config = _hold_stage_config(workspace)
    return _validate_global_routing_rc(config.get("global_routing_rc", {}), label="hold_stage")


def _setup_global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict] | None:
    config = _setup_stage_config(workspace)
    raw = config.get("global_routing_rc")
    if not raw:
        return None
    return _validate_global_routing_rc(raw, label="setup_stage")


def sizer_setup_rc(step: EccStep) -> Path:
    script_dir = step.script.dir
    if script_dir is None:
        raise ValueError("sizer step is missing script directory")
    return Path(script_dir) / SIZER_SETUP_RC_NAME


def _format_layer_rc_lines(
    corner: str, layers: dict, vias: dict, *, corner_name: str = ""
) -> list[str]:
    corner_arg = f"-corner {corner_name} " if corner_name else ""
    lines = [f"# source corner: {corner}"]
    for name, value in layers.items():
        # CX55 Liberty declares pulling_resistance_unit as 1kohm and
        # capacitive_load_unit as 1pf. The config keeps physical RC units;
        # set_layer_rc consumes the Liberty UI units.
        resistance_command = float(value["resistance_ohm_per_um"]) / 1000.0
        capacitance_command = float(value["capacitance_pf_per_um"])
        lines.append(
            f"set_layer_rc {corner_arg}-layer "
            f"{name} -resistance {resistance_command:.12g} "
            f"-capacitance {capacitance_command:.12g}"
        )
    for name, value in vias.items():
        resistance_command = float(value["resistance_ohm"]) / 1000.0
        lines.append(f"set_layer_rc {corner_arg}-via {name} -resistance {resistance_command:.12g}")
    return lines


def _setup_rc_text(workspace: Workspace) -> str | None:
    rc = _setup_global_routing_rc(workspace)
    if rc is None:
        return None
    corner, layers, vias = rc
    return "\n".join(_format_layer_rc_lines(corner, layers, vias, corner_name="")) + "\n"


def sizer_hold_rc(step: EccStep) -> Path:
    script_dir = step.script.dir
    if script_dir is None:
        raise ValueError("sizer step is missing script directory")
    return Path(script_dir) / SIZER_HOLD_RC_NAME


def _hold_rc_text(workspace: Workspace, *, corner_name: str = "min") -> str:
    lines: list[str] = []
    setup_rc = _setup_global_routing_rc(workspace)
    if setup_rc is not None and corner_name == "min":
        s_corner, s_layers, s_vias = setup_rc
        lines.extend(_format_layer_rc_lines(s_corner, s_layers, s_vias, corner_name="typ"))
    corner, layers, vias = _global_routing_rc(workspace)
    lines.extend(_format_layer_rc_lines(corner, layers, vias, corner_name=corner_name))
    return "\n".join(lines) + "\n"


def sizer_staging_def(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is None:
        raise ValueError("sizer step is missing a timing_optimization workdir")
    return Path(workdir) / SIZER_STAGING_DEF_NAME


def sizer_staging_verilog(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is None:
        raise ValueError("sizer step is missing a timing_optimization workdir")
    return Path(workdir) / SIZER_STAGING_VERILOG_NAME


def sizer_setup_staging_def(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is None:
        raise ValueError("sizer step is missing a timing_optimization workdir")
    return Path(workdir) / SIZER_SETUP_STAGING_DEF_NAME


def sizer_setup_staging_verilog(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is None:
        raise ValueError("sizer step is missing a timing_optimization workdir")
    return Path(workdir) / SIZER_SETUP_STAGING_VERILOG_NAME


def min_corner_libs(workspace: Workspace) -> list[Path]:
    """Select the hold RC scenario, including its early macro models.

    Paths are consumed verbatim: workspace configuration already anchors
    sta_ecc.json liberty paths under the PDK root, the same contract every
    other sta_ecc.json reader relies on.
    """
    config_path = workspace.config.get(StepEnum.STA.value)
    sta_config = json_read(config_path) if config_path else {}
    groups = sta_config.get("liberty", [])
    if not any(group["corner"] == "MIN" for group in groups):
        return []

    if _hold_rc_mode(workspace) == "global_routing":
        scenario = _global_routing_rc(workspace)[0]
    else:
        wire_rc = _placement_wire_rc(workspace)
        scenario = wire_rc[0] if wire_rc is not None else ""
    rc_corner = scenario.partition("/")[2]
    liberty = select_liberty_group(groups, "MIN", rc_corner)
    if liberty is None:
        raise ValueError(f"No STA Liberty group for Sizer hold corner {scenario or 'MIN'}")

    # OpenSTA remaps scene cells as libraries are read. Load explicit early
    # models last so they override the base models in Sizer's min scene.
    return [Path(path) for path in [*liberty["path"], *liberty.get("min_path", [])]]


def _preplace_mode(workspace: Workspace) -> str:
    config_path = workspace.config.get("sizer")
    if not config_path:
        return "remove_buffers"
    config = json_read_strict(config_path)
    if not isinstance(config, dict):
        raise JsonReadError(f"Sizer config must be an object: {config_path}")
    mode = str(config.get("preplace_mode", "remove_buffers") or "remove_buffers").strip().lower()
    if mode not in {"preplace", "remove_buffers"}:
        raise ValueError(f"Unsupported preplace_mode: {mode!r}")
    return mode


def _cmd_text(workspace: Workspace, step: EccStep) -> str:
    from rosettakit import cmdfile

    command = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)

    command.flag("useOpenSTA")
    command.option("use_gr_rc", int(step.name == SkippableStepEnum.TIMING_OPT.value))
    if step.name == StepEnum.PREPLACE.value:
        if _preplace_mode(workspace) == "remove_buffers":
            command.flag("remove_buffers")
        else:
            command.flag("preplace")
    command.option("top", workspace.design.top_module or workspace.design.name)
    command.option(
        "def",
        step.input.def_ or "",
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option(
        "v",
        step.input.verilog or "",
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option(
        "sdc",
        step_tcl_path(workspace, step),
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option("outputPath", ".")
    command.option(
        "def_out_path",
        sizer_staging_def(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "verilog_out_path",
        sizer_staging_verilog(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    _append_route_layer_options(command, workspace)
    return command.build()


def _hold_cmd_text(workspace: Workspace, step: EccStep) -> str:
    from rosettakit import cmdfile

    command = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)
    command.flag("useOpenSTA")
    rc_mode = _hold_rc_mode(workspace)
    command.option("use_gr_rc", int(rc_mode == "global_routing"))
    command.option("top", workspace.design.top_module or workspace.design.name)
    command.option(
        "def",
        sizer_setup_staging_def(step),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "v",
        sizer_setup_staging_verilog(step),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "sdc",
        step_tcl_path(workspace, step),
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option("outputPath", ".")
    command.option(
        "def_out_path",
        sizer_staging_def(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "verilog_out_path",
        sizer_staging_verilog(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    _append_route_layer_options(command, workspace)
    hold_margin = 0.05
    dp_padding = 1 if step.name == SkippableStepEnum.TIMING_OPT.value else None
    hold_stage = _hold_stage_config(workspace)
    if hold_stage:
        configured = hold_stage.get("hold_margin", hold_margin)
        hold_margin = float(configured)
        if "dp_padding" in hold_stage and hold_stage["dp_padding"] is not None:
            dp_padding = int(hold_stage["dp_padding"])
    if hold_margin < 0:
        raise ValueError("sizer hold_margin must be non-negative")
    command.option("hold_margin", hold_margin)
    if dp_padding is not None:
        if dp_padding < 0:
            raise ValueError("sizer dp_padding must be non-negative")
        command.option("dp_padding", dp_padding)
    if rc_mode == "placement":
        _append_placement_wire_rc_options(command, workspace)
    command.flag("hold_only")
    return command.build()


def _vt_environment(workspace: Workspace) -> str:
    """Explicit process VT groups, read from the merged sizer_ecc.json."""
    config_path = workspace.config.get("sizer")
    if not config_path:
        return "-num_vt 1\n"
    # Strict: a malformed or non-object config must not read as "one VT group",
    # which would silently substitute different process settings.
    config = json_read_strict(config_path)
    if not isinstance(config, dict):
        raise JsonReadError(f"Sizer config must be an object: {config_path}")
    suffixes = config.get("vt_suffixes", [])
    # Validate the shape before measuring it: a bare string has a length and
    # iterates into characters, so it would otherwise pass as VT groups.
    if not isinstance(suffixes, list) or not all(isinstance(item, str) for item in suffixes):
        raise ValueError("Sizer vt_suffixes must be a list of strings")
    if not suffixes:
        return "-num_vt 1\n"
    # The current native ABI has three ordered slots. Package authors supply
    # groups from slow/high-threshold to fast/low-threshold.
    if len(suffixes) > 3:
        raise ValueError("Sizer backend supports at most three ordered VT groups")
    if len(suffixes) != len(set(suffixes)):
        raise ValueError("duplicate Sizer VT suffix")
    lines = [f"-num_vt {len(suffixes)}"]
    for slot, suffix in zip(("hvt", "nvt", "lvt"), suffixes, strict=False):
        if not suffix or any(character.isspace() for character in suffix):
            raise ValueError("Sizer VT suffix must be a nonempty token")
        lines.append(f"-suffix_{slot} {suffix}")
    return "\n".join(lines) + "\n"


def set_cmd_gr_guide(cmd_path: str | Path, guide_path: Path | None) -> None:
    """Update or remove ``-gr_guide`` inside an existing Sizer cmd file."""
    path = Path(cmd_path)
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("-gr_guide ")
    ]
    if guide_path is not None:
        lines.append(f"-gr_guide {Path(guide_path).resolve()}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_setup_polish_config(
    workspace: Workspace,
    step: EccStep,
    *,
    gr_guide: Path | None = None,
) -> tuple[str, str]:
    """Write a post-GR-refresh setup-polish cmd file reusing the setup env."""
    from rosettakit import cmdfile

    env_path = step.script.sizer_env
    cmd_path = step.script.sizer_cmd
    if env_path is None or cmd_path is None:
        raise ValueError("sizer step is missing script env/cmd paths")

    polish_cmd = Path(cmd_path).with_name(f"{Path(cmd_path).stem}_polish{Path(cmd_path).suffix}")
    command = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)
    command.flag("useOpenSTA")
    command.option("use_gr_rc", 1)
    command.flag("setup_polish")
    command.option("top", workspace.design.top_module or workspace.design.name)
    command.option(
        "def",
        sizer_setup_staging_def(step),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "v",
        sizer_setup_staging_verilog(step),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "sdc",
        step_tcl_path(workspace, step),
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option("outputPath", ".")
    command.option(
        "def_out_path",
        sizer_staging_def(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "verilog_out_path",
        sizer_staging_verilog(step).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    _append_route_layer_options(command, workspace)
    polish_cmd.parent.mkdir(parents=True, exist_ok=True)
    polish_cmd.write_text(command.build(), encoding="utf-8")
    if gr_guide is not None:
        set_cmd_gr_guide(polish_cmd, gr_guide)
    return str(env_path), str(polish_cmd)


def build_hold_config(
    workspace: Workspace,
    step: EccStep,
    libs: Sequence[Path],
    *,
    gr_guide: Path | None = None,
) -> None:
    """Write the FF/MIN hold-only Sizer scripts for *step*."""
    env_path = step.script.sizer_hold_env
    cmd_path = step.script.sizer_hold_cmd
    if env_path is None or cmd_path is None:
        raise ValueError("sizer step is missing script env/cmd paths")

    env_template = _sizer_env_template()
    _copy_or_seed_template(env_template, Path(env_path), "-num_vt 1\n")
    _append_text(Path(env_path), _vt_environment(workspace))
    _append_text(Path(env_path), _tech_text(workspace, min_libs=libs))
    Path(cmd_path).parent.mkdir(parents=True, exist_ok=True)
    rc_path = sizer_hold_rc(step)
    if _hold_rc_mode(workspace) == "global_routing":
        rc_path.write_text(_hold_rc_text(workspace), encoding="utf-8")
        _append_text(Path(env_path), f"-setRCFile {rc_path.resolve()}\n")
    else:
        rc_path.unlink(missing_ok=True)
    Path(cmd_path).write_text(_hold_cmd_text(workspace, step), encoding="utf-8")
    if gr_guide is not None and _hold_rc_mode(workspace) == "global_routing":
        set_cmd_gr_guide(cmd_path, gr_guide)


def clear_hold_config(step: EccStep) -> None:
    """Remove stale hold-pass scripts when no MIN corner is declared."""
    for path in (step.script.sizer_hold_env, step.script.sizer_hold_cmd):
        if path is not None:
            Path(path).unlink(missing_ok=True)
    if step.script.dir is not None:
        (Path(step.script.dir) / SIZER_HOLD_RC_NAME).unlink(missing_ok=True)


def build_midplace_sizer_scripts(
    workspace: Workspace,
    step: EccStep,
    *,
    workdir: Path,
    input_def: Path,
    input_verilog: Path | None,
    output_def: Path,
    output_verilog: Path,
    resyn_enable: bool = True,
    resyn_force: bool = False,
    resyn_max_util: float = 0.95,
    resyn_max_util_delta: float = 0.12,
    resyn_area_weight: float = 1.5,
) -> tuple[Path, Path]:
    """Write ``midplace_sizer.env`` and ``midplace_sizer.cmd`` for mid-placement Sizer."""
    from rosettakit import cmdfile

    if not (0.0 < float(resyn_max_util) <= 1.0):
        raise ValueError("resyn_max_util must be in (0, 1]")
    if not (0.0 < float(resyn_max_util_delta) <= 1.0):
        raise ValueError("resyn_max_util_delta must be in (0, 1]")
    if float(resyn_area_weight) < 0.0:
        raise ValueError("resyn_area_weight must be >= 0")

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    env_path = workdir / "midplace_sizer.env"
    cmd_path = workdir / "midplace_sizer.cmd"

    env_template = _sizer_env_template()
    _copy_or_seed_template(env_template, env_path, "-num_vt 1\n")
    _append_text(env_path, _vt_environment(workspace))
    _append_text(env_path, _tech_text(workspace))

    command = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)
    command.flag("useOpenSTA")
    command.option("use_gr_rc", 0)
    command.flag("midplace")
    command.option("resyn_enable", int(bool(resyn_enable)))
    command.option("resyn_force", int(bool(resyn_force)))
    command.option("resyn_max_util", float(resyn_max_util))
    command.option("resyn_max_util_delta", float(resyn_max_util_delta))
    command.option("resyn_area_weight", float(resyn_area_weight))
    command.option("top", workspace.design.top_module or workspace.design.name)
    command.option("def", Path(input_def).resolve(), value_type=cmdfile.ValueType.PATH)
    command.option(
        "v",
        Path(input_verilog).resolve() if input_verilog else "",
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option(
        "sdc",
        step_tcl_path(workspace, step),
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option("outputPath", ".")
    command.option(
        "def_out_path",
        Path(output_def).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    command.option(
        "verilog_out_path",
        Path(output_verilog).resolve(),
        value_type=cmdfile.ValueType.PATH,
    )
    _append_route_layer_options(command, workspace)
    cmd_path.write_text(command.build(), encoding="utf-8")
    return env_path, cmd_path


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    env_template = _sizer_env_template()
    env_path = step.script.sizer_env
    cmd_path = step.script.sizer_cmd
    if env_path is None or cmd_path is None:
        raise ValueError("sizer step is missing script env/cmd paths")

    _copy_or_seed_template(env_template, env_path, "-num_vt 1\n")
    Path(cmd_path).parent.mkdir(parents=True, exist_ok=True)
    with Path(cmd_path).open("w", encoding="utf-8"):
        pass

    _append_text(env_path, _vt_environment(workspace))
    _append_text(env_path, _tech_text(workspace))
    if step.name == SkippableStepEnum.TIMING_OPT.value and step.script.dir is not None:
        setup_rc_path = sizer_setup_rc(step)
        setup_rc_text = _setup_rc_text(workspace)
        if setup_rc_text is not None:
            setup_rc_path.parent.mkdir(parents=True, exist_ok=True)
            setup_rc_path.write_text(setup_rc_text, encoding="utf-8")
            _append_text(env_path, f"-setRCFile {setup_rc_path.resolve()}\n")
        else:
            setup_rc_path.unlink(missing_ok=True)
    _append_text(cmd_path, _cmd_text(workspace, step))

    hold_libs = min_corner_libs(workspace)
    if hold_libs:
        build_hold_config(workspace, step, hold_libs)
    else:
        clear_hold_config(step)

    build_sub_flow(workspace=workspace, workspace_step=step)
    build_checklist(workspace=workspace, workspace_step=step)
