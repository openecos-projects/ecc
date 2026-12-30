#!/usr/bin/env python
import math
import os
import stat
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from rosettakit import tcl

from chipcompiler.data.artifacts.names import SUBFLOW_FILENAME, output_verilog_path
from chipcompiler.data.flow.selection import resolve_no_clock
from chipcompiler.data.parameter_schema import (
    DEFAULT_SYNTHESIS_STRATEGY,
    SYNTHESIS_STRATEGY_CHOICES,
)
from chipcompiler.data.pdk import DEFAULT_ABC_LOAD
from chipcompiler.data.step import new_step_directory
from chipcompiler.data.workspace.layout import (
    AnalysisPaths,
    ChecklistState,
    LogPaths,
    ScriptPaths,
    StepInput,
    SubflowState,
    YosysData,
    YosysFeature,
    YosysOutput,
    YosysReport,
    YosysStep,
)
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.sdc import NO_CLOCK_FREQUENCY_MHZ, is_generated_sdc
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.utility import json_read
from chipcompiler.utility.path import require_path


def _abspath(path: Path | str | None) -> str:
    """Convert path to absolute path, handling empty strings."""
    if not path:
        return ""
    return os.path.abspath(path)


def synthesis_libraries(paths: list[Path]) -> list[str]:
    """Return existing, unique libraries allowed for Yosys synthesis."""
    unique_paths = []
    seen = set()

    for path in paths:
        if not path or not path.is_file():
            continue
        # ICS55 HVT libraries are backend-only.
        if "_9thvt_" in path.name.lower():
            continue
        abs_path = os.path.abspath(path)
        if abs_path in seen:
            continue
        unique_paths.append(abs_path)
        seen.add(abs_path)

    return unique_paths


def _workspace_libs(workspace: Workspace) -> list[Path]:
    """Read extra liberty files from the workspace DB config."""
    db_config = json_read(workspace.config.get("db", ""))
    lib_paths = db_config.get("INPUT", {}).get("lib_path", [])
    if isinstance(lib_paths, str):
        lib_paths = [lib_paths]
    if not isinstance(lib_paths, list):
        return []

    return [Path(path) for path in lib_paths if path]


def _plain_verilog_filelist_paths(filelist: str) -> list[str] | None:
    """Return plain Verilog sources when a filelist needs no Slang features."""
    try:
        lines = Path(filelist).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    sources = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if line.startswith(("+", "-", "@")):
            return None
        source = Path(line.strip('"'))
        if not source.is_absolute():
            source = Path(filelist).parent / source
        if source.suffix.lower() != ".v" or not source.is_file():
            return None
        sources.append(str(source.resolve()))

    return sources or None


def _declared_filelist(workspace: Workspace) -> str:
    raw_filelist = workspace.design.input_filelist or workspace.parameters.data.get("file_list", "")
    filelist = str(raw_filelist) if isinstance(raw_filelist, (str, Path)) else ""
    return filelist if filelist and os.path.exists(filelist) else ""


def synthesis_rtl(workspace: Workspace, step: WorkspaceStep) -> Path | None:
    """The RTL the Synthesis step reads: its filelist, else its RTL file."""
    if filelist := _declared_filelist(workspace):
        return Path(filelist)
    rtl_file = step.input.verilog
    return Path(rtl_file) if rtl_file else None


#: The macros each Synthesis frontend defines: the native ``read_verilog``
#: predefines SYNTHESIS and YOSYS; ``read_slang`` is given SYNTHESIS
#: (``yosys_synthesis.tcl``).
_NATIVE_DEFINES = ("SYNTHESIS", "YOSYS")
_SLANG_DEFINES = ("SYNTHESIS",)


def _native_rtl_sources(workspace: Workspace, rtl_file: Path | str) -> list[str] | None:
    """The sources the native ``read_verilog`` reads; None when Slang is required."""
    if filelist := _declared_filelist(workspace):
        return _plain_verilog_filelist_paths(filelist)
    if rtl_file and os.path.exists(rtl_file) and Path(rtl_file).suffix.lower() == ".v":
        return [os.path.abspath(rtl_file)]
    return None


def synthesis_reads_filelist(workspace: Workspace, rtl: Path | str) -> bool:
    """Whether *rtl*, the RTL Synthesis reads (:func:`synthesis_rtl`), is its filelist.

    Decided by role, not by name: a generated filelist has no suffix.
    """
    filelist = _declared_filelist(workspace)
    return bool(filelist) and os.path.abspath(filelist) == os.path.abspath(rtl)


def synthesis_defines(workspace: Workspace, rtl: Path | str) -> tuple[str, ...]:
    """The macros Synthesis defines while reading *rtl*, its :func:`synthesis_rtl`."""
    native = _native_rtl_sources(workspace, rtl) is not None
    return _NATIVE_DEFINES if native else _SLANG_DEFINES


def _yosys_source_config(workspace: Workspace, step: WorkspaceStep) -> tuple[bool, list[str], str]:
    """Classify RTL input as native-Verilog or Slang-required."""
    native_sources = _native_rtl_sources(workspace, step.input.verilog or "")
    if native_sources is not None:
        return False, native_sources, ""
    return True, [], _declared_filelist(workspace)


def _slang_extra_args(workspace: Workspace) -> list[str]:
    """Extract and validate extra CLI arguments for ``yosys read_slang``."""
    synthesis_cfg = workspace.parameters.data.get("synthesis")
    if synthesis_cfg is None:
        return []
    if not isinstance(synthesis_cfg, Mapping):
        raise ValueError("synthesis parameters must be a table")
    raw_args = synthesis_cfg.get("slang_args", [])
    if raw_args is None:
        return []
    if not isinstance(raw_args, list):
        raise ValueError("synthesis.slang_args must be a list of strings")

    extra_args: list[str] = []
    for item in raw_args:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("synthesis.slang_args entries must be non-empty strings")
        if any(ch in item for ch in ("\n", "\r", "\0")):
            raise ValueError("synthesis.slang_args entries must not contain control newlines")
        token = item.strip()
        if token in {"--top", "--cmd-file"} or token.startswith(
            ("--top=", "--cmd-file=", "-f", "-F", "-C")
        ):
            raise ValueError(
                f"synthesis.slang_args must not override top module or filelist flags: {token!r}"
            )
        extra_args.append(token)
    return extra_args


def _synthesis_strategy(workspace: Workspace) -> str:
    """Resolve and validate the Yosys/ABC strategy for global_var.tcl."""
    synthesis_cfg = workspace.parameters.data.get("synthesis")
    if synthesis_cfg is not None and not isinstance(synthesis_cfg, Mapping):
        raise ValueError("synthesis parameters must be a table")
    raw_strategy = synthesis_cfg.get("strategy") if isinstance(synthesis_cfg, Mapping) else None
    # Explicit workspace parameter overrides legacy YOSYS_SYNTH_STRATEGY env var.
    if raw_strategy is None:
        env_strategy = os.environ.get("YOSYS_SYNTH_STRATEGY", "").strip()
        strategy = env_strategy or DEFAULT_SYNTHESIS_STRATEGY
    else:
        if not isinstance(raw_strategy, str) or not raw_strategy.strip():
            raise ValueError("synthesis.strategy must be a non-empty string")
        strategy = " ".join(raw_strategy.strip().split())
    if strategy not in SYNTHESIS_STRATEGY_CHOICES:
        raise ValueError(
            f"invalid synthesis.strategy {strategy!r}; "
            "expected DELAY 0-11, AREA 0-8, or BALANCE 0-7"
        )
    return strategy


def _has_retained_clock(workspace: Workspace, params: Mapping[str, object]) -> bool:
    """Return True when the workspace or parameters retain a clock definition."""
    if (
        workspace.pdk.sdc is not None
        and workspace.pdk.sdc.is_file()
        and not is_generated_sdc(workspace.pdk.sdc)
    ):
        return True
    clock = params.get("clock_port") if "clock_port" in params else params.get("clock")
    if isinstance(clock, str) and clock.strip():
        return True
    return SdcInputs.from_parameters(dict(params)).has_clock_inputs


def is_clockless_synthesis(workspace: Workspace) -> bool:
    """Return True when synthesis targets a combinational design without a clock.

    Delegates policy resolution to ``resolve_no_clock`` and checks that neither
    parameters nor an external user SDC file retain a clock definition. Legacy
    workspaces without clock metadata keep the strict positive frequency check.
    """
    params = workspace.parameters.data
    raw_flow = params.get("_flow")
    flow_config = raw_flow if isinstance(raw_flow, Mapping) else None
    materials = params if ("clock" in params or "clock_port" in params) else None
    decision = resolve_no_clock(flow_config, materials=materials)
    return decision.enabled and not _has_retained_clock(workspace, params)


def _resolve_clk_freq_mhz(workspace: Workspace, *, clockless: bool) -> int | float:
    """Validate frequency_max and supply a nominal positive ABC delay target if clockless."""
    freq_mhz = workspace.parameters.data.get("frequency_max")
    if freq_mhz is None:
        if clockless:
            return NO_CLOCK_FREQUENCY_MHZ
        raise ValueError("CLK_FREQ_MHZ (Frequency max [MHz]) not set")
    if (
        isinstance(freq_mhz, bool)
        or not isinstance(freq_mhz, (int, float))
        or not math.isfinite(freq_mhz)
        or freq_mhz < 0
    ):
        raise ValueError(f"CLK_FREQ_MHZ must be positive number, got {freq_mhz}")
    if freq_mhz == 0:
        if clockless:
            return NO_CLOCK_FREQUENCY_MHZ
        raise ValueError(f"CLK_FREQ_MHZ must be positive number, got {freq_mhz}")
    return int(freq_mhz) if isinstance(freq_mhz, float) and freq_mhz.is_integer() else freq_mhz


def generate_global_var_tcl(
    workspace: Workspace, step: YosysStep, *, area_estimate: bool = False
) -> str:
    """Generate global_var.tcl content dynamically from workspace configuration."""
    if not workspace.design.top_module and not area_estimate:
        raise ValueError("TOP_NAME (workspace.design.top_module) not set")

    clockless = is_clockless_synthesis(workspace)
    clk_freq_mhz = _resolve_clk_freq_mhz(workspace, clockless=clockless)

    rtl_file = step.input.verilog or ""
    filelist = (
        workspace.design.input_filelist
        if workspace.design.input_filelist
        else workspace.parameters.data.get("file_list", "")
    )

    # Prefer filelist if available, otherwise use rtl_file --- IGNORE ---
    has_valid_filelist = filelist and os.path.exists(filelist)
    has_valid_rtl = rtl_file and os.path.exists(rtl_file)

    if not has_valid_filelist and not has_valid_rtl:
        raise ValueError(f"Neither RTL_FILE ({rtl_file}) nor filelist ({filelist}) exists")

    top_design = workspace.design.top_module

    # Convert all paths to absolute since Yosys runs in script/ subdirectory
    netlist_file = _abspath(step.output.verilog or "")
    netlist_sim_file = _abspath(step.output.sim_verilog or "")
    # Keep timing cell list separate from report/synthesis_stat.json so Yosys
    # `select -write` does not overwrite the JSON stat file with DFF instance names.
    report_dir = step.report.dir or (Path(step.report.stat).parent if step.report.stat else None)
    timing_cell_stat_rpt = (
        _abspath(report_dir / f"{step.name}_timing_cells.rpt") if report_dir is not None else ""
    )
    timing_cell_count_rpt = _abspath(step.report.check)
    generic_stat_json = _abspath(step.report.stat)
    synth_stat_json = _abspath(step.feature.stat)
    synth_check_rpt = _abspath(step.report.check)
    data_dir = _abspath(step.data.dir)

    keep_hierarchy = "false"

    pdk = workspace.pdk
    dont_use_cells = pdk.dont_use if pdk.dont_use else []

    tie_low_cell = pdk.tie_low_cell if pdk.tie_low_cell else ""
    tie_high_cell = pdk.tie_high_cell if pdk.tie_high_cell else ""
    abc_driver_cell = pdk.abc_driver_cell
    abc_load = pdk.abc_load if pdk.abc_load else DEFAULT_ABC_LOAD

    lib_stdcell_paths = workspace.pdk.libs if workspace.pdk.libs else []
    workspace_lib_paths = _workspace_libs(workspace)
    lib_stdcell = synthesis_libraries(lib_stdcell_paths)
    lib_files = synthesis_libraries(lib_stdcell_paths + workspace_lib_paths)

    script = tcl.Script()
    script.comment("Auto-generated by builder.py - DO NOT EDIT MANUALLY")
    script.comment("Generated configuration for Yosys synthesis")
    script.comment(f"Timestamp: {time.strftime('%a %b %e %H:%M:%S %Z %Y')}")
    script.blank_line()
    if area_estimate:
        script.set("area_estimate", "1")
    script.set("top_design", tcl.word(top_design))
    script.set("clk_freq_mhz", clk_freq_mhz)
    script.set("no_clock", "true" if clockless else "false")
    script.set("synth_strategy", tcl.word(_synthesis_strategy(workspace)))
    script.blank_line()

    use_slang, native_rtl_files, slang_filelist = _yosys_source_config(workspace, step)
    step.data.requires_slang = use_slang
    slang_extra_args = _slang_extra_args(workspace)

    script.set("use_slang", "true" if use_slang else "false")
    script.set_list("slang_extra_args", slang_extra_args)
    if use_slang and slang_filelist:
        script.comment("RTL source files (from filelist)")
        script.set_path("filelist", _abspath(slang_filelist))
    else:
        script.comment("RTL source files")
        script.set_list("rtl_file", native_rtl_files or [_abspath(rtl_file)])
    script.blank_line()

    golden_netlist_file = _abspath(step.output.golden_verilog or "")

    script.comment("Output files")
    script.set_path("final_netlist_file", netlist_file)
    script.set_path("final_netlist_sim_file", netlist_sim_file)
    if golden_netlist_file:
        script.set_path("golden_netlist_file", golden_netlist_file)
    script.set_path("timing_cell_stat_rpt", timing_cell_stat_rpt)
    script.set_path("timing_cell_count_rpt", timing_cell_count_rpt)
    script.set_path("generic_stat_json", generic_stat_json)
    script.set_path("synth_stat_json", synth_stat_json)
    script.set_path("synth_check_rpt", synth_check_rpt)
    script.blank_line()

    script.comment("Synthesis options")
    script.set("keep_hierarchy", keep_hierarchy)
    script.blank_line()

    script.comment("Cell configurations")
    script.set_list("dont_use_cells", dont_use_cells)
    script.set("tie_low_cell", tcl.word(tie_low_cell))
    script.set("tie_high_cell", tcl.word(tie_high_cell))
    script.set("abc_driver_cell", tcl.word(abc_driver_cell))
    script.set("abc_load", abc_load)
    script.blank_line()

    script.comment("Library files")
    script.set_list("lib_stdcell_list", lib_stdcell)
    script.set_list("lib_list", lib_files)
    script.blank_line()

    # Pins are resolved from the loaded Liberty in Tcl: outputs (tie, latch Q,
    # inverter/tbuf Y) by direction, and each enable as the leftover input.
    # Only the data/reset/set role names are PDK-level facts.
    script.comment("Latch and tri-state cell configurations")
    latch_cells = pdk.latch_cells
    latch_pins = pdk.latch_pins
    tbuf_pins = pdk.tbuf_pins
    script.set("latch_cell_n", tcl.word(latch_cells.get("$_DLATCH_N_", "")))
    script.set("latch_cell_p", tcl.word(latch_cells.get("$_DLATCH_P_", "")))
    script.set("latch_cell_nn0", tcl.word(latch_cells.get("$_DLATCH_NN0_", "")))
    script.set("latch_cell_nn1", tcl.word(latch_cells.get("$_DLATCH_NN1_", "")))
    script.set("latch_cell_pn0", tcl.word(latch_cells.get("$_DLATCH_PN0_", "")))
    script.set("latch_cell_pn1", tcl.word(latch_cells.get("$_DLATCH_PN1_", "")))
    script.set("latch_pin_data", tcl.word(latch_pins.get("data", "")))
    script.set("latch_pin_reset", tcl.word(latch_pins.get("reset", "")))
    script.set("latch_pin_set", tcl.word(latch_pins.get("set", "")))
    script.set("inverter_cell", tcl.word(pdk.inverter_cell))
    script.set("tbuf_cell", tcl.word(pdk.tbuf_cell))
    script.set("tbuf_pin_data", tcl.word(tbuf_pins.get("data", "")))
    script.blank_line()

    script.comment("Working directories")
    script.set_path("tmp_dir", os.path.join(data_dir, "tmp"))
    script.blank_line()
    script.comment("##############")
    script.blank_line()

    script.comment("Calculate clock period in picoseconds")
    script.set_expr("clk_period_ps", "1000000.0 / $clk_freq_mhz")
    script.blank_line()

    script.comment("Create directories")
    script.file_mkdir(tcl.var("tmp_dir"))
    script.set("stat_dir", tcl.call("file", "dirname", tcl.var("synth_stat_json")))
    with script.if_not(tcl.file_isdirectory(tcl.var("stat_dir"))):
        script.file_mkdir(tcl.var("stat_dir"))

    return script.build()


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
) -> YosysStep:
    """
    Build the synthesis step in the specified workspace.

    Note: input_def is not used for synthesis, only input_verilog (RTL).
    Synthesis doesn't produce DEF; output_def points to verilog for flow compatibility.
    """
    design = workspace.design.name
    directory = step_directory or Path(workspace.directory) / new_step_directory(step_name, "yosys")
    output_dir = directory / "output"
    data_dir = directory / "data"

    return YosysStep(
        name=step_name,
        tool="yosys",
        version="0.1",
        directory=directory,
        input=StepInput(
            verilog=Path(input_verilog) if input_verilog else None,
            gds=Path(input_gds) if input_gds else None,
        ),
        output=YosysOutput(
            dir=output_dir,
            def_=Path(output_def) if output_def else output_dir / f"{design}_{step_name}.def.gz",
            verilog=(
                Path(output_verilog)
                if output_verilog
                else output_verilog_path(directory, design, step_name)
            ),
            sim_verilog=output_dir / f"{design}_{step_name}_sim.v.gz",
            golden_verilog=output_dir / f"{design}_{step_name}_golden.v.gz",
            json=output_dir / f"{design}_{step_name}.json",
            report=output_dir / f"{design}_{step_name}.rpt",
            image=output_dir / f"{design}_{step_name}.png",
        ),
        data=YosysData(dir=data_dir, tmp=data_dir / "tmp"),
        feature=YosysFeature(
            dir=directory / "feature",
            step=directory / "feature" / f"{step_name}.step.json",
            generic_stat=directory / "feature" / f"{step_name}_generic_stat.json",
            stat=directory / "feature" / f"{step_name}_stat.json",
        ),
        report=YosysReport(
            dir=directory / "report",
            stat=directory / "report" / f"{step_name}_stat.json",
            check=directory / "report" / f"{step_name}_check.rpt",
        ),
        log=LogPaths(
            dir=directory / "log",
            file=directory / "log" / f"{step_name}.log",
        ),
        script=ScriptPaths(
            dir=directory / "script",
            main=directory / "script" / f"{step_name}_main.tcl",
        ),
        analysis=AnalysisPaths(
            dir=directory / "analysis",
            metrics=directory / "analysis" / "qor_metrics.json",
            qor_metrics=directory / "analysis" / "qor_metrics.json",
            qor_summary=directory / "analysis" / "qor_summary.json",
            qor_hotspots=directory / "analysis" / "qor_hotspots.json",
        ),
        subflow=SubflowState(path=directory / SUBFLOW_FILENAME, steps=[]),
        checklist=ChecklistState(path=directory / "checklist.json", checklist=[]),
    )


def build_step_space(step: YosysStep) -> None:
    """
    Create the workspace directories for the given step.
    """
    if step.directory is None:
        raise ValueError("Yosys step directory is not configured")
    step_directory = step.directory
    step_directory.mkdir(parents=True, exist_ok=True)
    Path(step.output.dir or step_directory / "output").mkdir(parents=True, exist_ok=True)
    Path(step.data.dir or step_directory / "data").mkdir(parents=True, exist_ok=True)
    Path(step.data.tmp or step_directory / "data" / "tmp").mkdir(parents=True, exist_ok=True)
    Path(step.report.dir or step_directory / "report").mkdir(parents=True, exist_ok=True)
    Path(step.log.dir or step_directory / "log").mkdir(parents=True, exist_ok=True)
    Path(step.script.dir or step_directory / "script").mkdir(parents=True, exist_ok=True)
    Path(step.feature.dir or step_directory / "feature").mkdir(parents=True, exist_ok=True)
    Path(step.analysis.dir or step_directory / "analysis").mkdir(parents=True, exist_ok=True)


def stage_scripts(step: YosysStep) -> Path:
    """Stage the common Yosys Tcl implementation for a regular or ephemeral run."""
    import shutil

    def _copy_writable(src: Path, dst: Path):
        """Copy file and ensure it's writable."""
        shutil.copy2(src, dst)
        with suppress(OSError):
            os.chmod(dst, os.stat(dst).st_mode | stat.S_IWUSR)

    current_dir = Path(__file__).resolve().parent
    scripts_dir = current_dir / "scripts"
    script_dir = (
        Path(step.script.dir) if step.script.dir else require_path(step.directory, "step directory")
    )

    for file in ["yosys_synthesis.tcl", "init_tech.tcl", "replay.tcl"]:
        src = scripts_dir / file
        if src.exists():
            _copy_writable(src, script_dir / file)

    abc_script = scripts_dir / "abc-opt.script"
    if abc_script.exists():
        _copy_writable(abc_script, script_dir / "abc-opt.script")

    configs_dir = current_dir / "configs"
    aig_file = configs_dir / "lazy_man_synth_library.aig"
    if aig_file.exists():
        _copy_writable(aig_file, script_dir / "lazy_man_synth_library.aig")

    return script_dir


def prepare_step_scripts(workspace: Workspace, step: YosysStep) -> Path:
    """Stage TCL scripts and regenerate global_var.tcl without touching workspace checklists."""
    script_dir = stage_scripts(step)
    try:
        tcl_content = generate_global_var_tcl(workspace, step)
        global_var_path = script_dir / "global_var.tcl"
        with global_var_path.open("w") as f:
            f.write(tcl_content)
    except (ValueError, OSError) as e:
        print(f"Error generating global_var.tcl: {e}")
        raise
    return script_dir


def build_step_config(workspace: Workspace, step: YosysStep):
    """
    Build the configuration files for the synthesis step.

    Creates the following directory structure:
    - script/ subdirectory with all prepared TCL scripts
    - data/ subdirectory with generated files
    """
    prepare_step_scripts(workspace, step)

    # build subflow json
    build_sub_flow(workspace=workspace, workspace_step=step)

    build_checklist(workspace=workspace, workspace_step=step)


def build_sub_flow(workspace: Workspace, workspace_step: YosysStep):
    from .subflow import YosysSubFlow

    subflow = YosysSubFlow(workspace=workspace, workspace_step=workspace_step)

    subflow.build_sub_flow()


def build_checklist(workspace: Workspace, workspace_step: YosysStep):
    from .checklist import YosysChecklist

    checklist = YosysChecklist(
        workspace=workspace, workspace_step=workspace_step, init_checklist=False
    )

    checklist.build_checklist()


def build_environment(workspace: Workspace, step: YosysStep):
    """
    Build the environment for the given step.
    """
    pass
