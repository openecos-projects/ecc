import shutil
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.data.artifacts.names import output_verilog_path
from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.step import new_step_directory
from chipcompiler.data.types import SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.utility import JsonReadError, json_read_strict

from .corners import _global_routing_rc as _global_routing_rc
from .corners import _hold_rc_mode as _hold_rc_mode
from .corners import _hold_stage_config as _hold_stage_config
from .corners import _placement_wire_rc as _placement_wire_rc
from .corners import _setup_global_routing_rc as _setup_global_routing_rc
from .corners import _setup_stage_config as _setup_stage_config
from .corners import _sizer_config as _sizer_config
from .corners import _validate_global_routing_rc as _validate_global_routing_rc
from .corners import min_corner_libs as min_corner_libs
from .utility import find_sizer_root

SIZER_STAGING_DEF_NAME = "sizer.def.gz"
SIZER_STAGING_VERILOG_NAME = "sizer.v.gz"
SIZER_PRE_DP_STAGING_DEF_NAME = "sizer_pre_dp.def.gz"
SIZER_PRE_DP_STAGING_VERILOG_NAME = "sizer_pre_dp.v.gz"
SIZER_SETUP_STAGING_DEF_NAME = "sizer_setup.def.gz"
SIZER_SETUP_STAGING_VERILOG_NAME = "sizer_setup.v.gz"
SIZER_SETUP_RC_NAME = "setup.rc_file"
SIZER_HOLD_ENV_NAME = "hold.env_file"
SIZER_HOLD_CMD_NAME = "hold.cmd_file"
SIZER_HOLD_RC_NAME = "hold.rc_file"
SIZER_POST_DP_CMD_NAME = "post_dp.cmd_file"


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
        output_verilog = output_verilog_path(step_directory, workspace.design.name, step_name)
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
    input_gds: Path | None = None,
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
        input_gds=input_gds,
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
    setup_libs = workspace.pdk.libs if libs is None else libs
    require_installed_liberty(setup_libs)
    env.options(
        "lib",
        setup_libs,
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


def _append_placement_wire_rc_options(command, workspace: Workspace) -> None:
    placement_wire_rc = _placement_wire_rc(workspace)
    if placement_wire_rc is None:
        return
    corner, resistance, capacitance = placement_wire_rc
    command.option("placement_wire_rc_corner", corner)
    command.option("placement_wire_resistance_ohm_per_um", resistance)
    command.option("placement_wire_capacitance_pf_per_um", capacitance)


def sizer_setup_rc(step: EccStep) -> Path:
    script_dir = step.script.dir
    if script_dir is None:
        raise ValueError("sizer step is missing script directory")
    return Path(script_dir) / SIZER_SETUP_RC_NAME


def sizer_hold_rc(step: EccStep) -> Path:
    script_dir = step.script.dir
    if script_dir is None:
        raise ValueError("sizer step is missing script directory")
    return Path(script_dir) / SIZER_HOLD_RC_NAME


def sizer_post_dp_cmd(step: EccStep) -> Path:
    script_dir = step.script.dir
    if script_dir is None:
        raise ValueError("sizer step is missing script directory")
    return Path(script_dir) / SIZER_POST_DP_CMD_NAME


def _hold_rc_text(workspace: Workspace, *, corner_name: str = "min") -> str:
    return _layer_rc_text(*_global_routing_rc(workspace), corner_name=corner_name)


def _layer_rc_text(corner: str, layers: dict, vias: dict, *, corner_name: str) -> str:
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
    return "\n".join(lines) + "\n"


def _sizer_workdir(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is None:
        raise ValueError("sizer step is missing a timing_optimization workdir")
    return Path(workdir)


def sizer_staging_def(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_STAGING_DEF_NAME


def sizer_staging_verilog(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_STAGING_VERILOG_NAME


def sizer_pre_dp_staging_def(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_PRE_DP_STAGING_DEF_NAME


def sizer_pre_dp_staging_verilog(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_PRE_DP_STAGING_VERILOG_NAME


def sizer_setup_staging_def(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_SETUP_STAGING_DEF_NAME


def sizer_setup_staging_verilog(step: EccStep) -> Path:
    return _sizer_workdir(step) / SIZER_SETUP_STAGING_VERILOG_NAME


def _cmd_text(
    workspace: Workspace,
    step: EccStep,
    *,
    input_def: Path | None = None,
    input_verilog: Path | None = None,
) -> str:
    from rosettakit import cmdfile

    command = cmdfile.CommandFile(prefix="-", dialect=cmdfile.PLAIN_DIALECT)

    command.flag("useOpenSTA")
    command.option("use_gr_rc", int(step.name == SkippableStepEnum.TIMING_OPT.value))
    if step.name == StepEnum.PREPLACE.value:
        command.flag("preplace")
    command.option("top", workspace.design.top_module or workspace.design.name)
    command.option(
        "def",
        input_def or step.input.def_ or "",
        value_type=cmdfile.ValueType.PATH,
        omit_empty=True,
    )
    command.option(
        "v",
        input_verilog or step.input.verilog or "",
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
    hold_margin = 0.1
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


def _write_rc_file(env_path: Path, rc_path: Path, text: str) -> None:
    rc_path.write_text(text, encoding="utf-8")
    _append_text(env_path, f"-setRCFile {rc_path.resolve()}\n")


def build_hold_config(workspace: Workspace, step: EccStep, libs: Sequence[Path]) -> None:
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
        _write_rc_file(env_path, rc_path, _hold_rc_text(workspace))
    else:
        rc_path.unlink(missing_ok=True)
    Path(cmd_path).write_text(_hold_cmd_text(workspace, step), encoding="utf-8")


def build_post_dp_config(workspace: Workspace, step: EccStep) -> Path:
    """Write the setup/DRV command for the refined layout used by the hold pass."""
    cmd_path = sizer_post_dp_cmd(step)
    text = _cmd_text(
        workspace,
        step,
        input_def=sizer_setup_staging_def(step),
        input_verilog=sizer_setup_staging_verilog(step),
    )
    cmd_path.parent.mkdir(parents=True, exist_ok=True)
    cmd_path.write_text(text, encoding="utf-8")
    return cmd_path


def clear_hold_config(step: EccStep) -> None:
    """Remove unused or stale hold-pass scripts for a step without hold repair."""
    for path in (step.script.sizer_hold_env, step.script.sizer_hold_cmd):
        if path is not None:
            Path(path).unlink(missing_ok=True)
    if step.script.dir is not None:
        sizer_hold_rc(step).unlink(missing_ok=True)
        sizer_post_dp_cmd(step).unlink(missing_ok=True)


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    env_template = _sizer_env_template()
    env_path = step.script.sizer_env
    cmd_path = step.script.sizer_cmd
    if env_path is None or cmd_path is None:
        raise ValueError("sizer step is missing script env/cmd paths")

    preplace = step.name == StepEnum.PREPLACE.value
    setup_rc = None if preplace else _setup_global_routing_rc(workspace)
    _copy_or_seed_template(env_template, env_path, "-num_vt 1\n")
    Path(cmd_path).parent.mkdir(parents=True, exist_ok=True)
    with Path(cmd_path).open("w", encoding="utf-8"):
        pass

    _append_text(env_path, _vt_environment(workspace))
    _append_text(env_path, _tech_text(workspace))
    if setup_rc is not None:
        _write_rc_file(env_path, sizer_setup_rc(step), _layer_rc_text(*setup_rc, corner_name=""))
    elif step.script.dir is not None:
        sizer_setup_rc(step).unlink(missing_ok=True)
    _append_text(cmd_path, _cmd_text(workspace, step))

    # Preplace has no hold pass, so it does not consume STA Liberty or hold settings.
    hold_libs = [] if preplace else min_corner_libs(workspace)
    if hold_libs:
        build_hold_config(workspace, step, hold_libs)
    else:
        clear_hold_config(step)

    build_sub_flow(workspace=workspace, workspace_step=step)
    build_checklist(workspace=workspace, workspace_step=step)
