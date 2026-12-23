"""Cross-check schema edits, generated tool inputs and runtime parameter precedence.

The solver exercises the production dictionary transformations with symbolic
operands. Concrete tests cover serialization and builders without running EDA.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from z3 import Const, Int, Or, Real, Solver, String, sat, unsat

from chipcompiler.data import (
    EccStep,
    StateEnum,
    StepEnum,
    ToolName,
    Workspace,
    create_workspace,
    get_design_parameters,
    refresh_workspace_config,
    save_parameter,
)
from chipcompiler.data.step_parameters import (
    STEP_PARAMS_KEY,
    is_step_scoped,
    step_key,
    step_parameter_view,
)
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.params import (
    ParamSchema,
    ResolvedParam,
    build_backend_overrides,
    build_config_overrides,
    build_step_params,
    lookup_schema,
    parse_cli_overrides,
    unset_workspace_param,
    update_workspace_param_value,
    workspace_param_value,
)
from chipcompiler.tools.ecc import builder as ecc
from chipcompiler.tools.ecc_dreamplace.config import write_step_config
from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule
from chipcompiler.tools.ecc_dreamplace.parameter_overrides import (
    apply_direct_config_overrides,
    apply_parameter_overrides,
)
from chipcompiler.tools.ecc_dreamplace.run_modes import (
    DreamplaceRunMode,
    force_mode_config,
)
from chipcompiler.tools.yosys import builder as yosys
from chipcompiler.utility import json_read_strict, json_write
from test.flow_fixture import current_flow_document

PLACEMENT = StepEnum.PLACEMENT.value
TIMING_FLAGS = ("with_sta", "timing_opt_flag", "timing_eval_flag", "differentiable_timing_obj")
GEOMETRY = (DreamplaceRunMode.MACRO_PLACEMENT, DreamplaceRunMode.LEGALIZATION)


def _schema(name: str) -> ParamSchema:
    schema = lookup_schema(name)
    assert schema is not None, name
    return schema


@pytest.fixture
def workspace(tmp_path: Path, minimal_ics55_pdk_factory) -> Workspace:
    rtl = tmp_path / "top.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    ws = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=rtl,
        pdk="ics55",
        parameters=get_design_parameters("ics55", "gcd"),
        pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"),
    )
    assert ws is not None
    ws.flow.data = current_flow_document(
        [{"name": PLACEMENT, "tool": ToolName.DREAMPLACE.value, "state": StateEnum.Unstart.value}]
    )
    return ws


def _refresh(ws: Workspace) -> None:
    assert save_parameter(ws.parameters)
    refresh_workspace_config(ws)


def _dreamplace_step(ws: Workspace, name: str = PLACEMENT) -> EccStep:
    return ecc.build_step(ws, name, None, None, tool=ToolName.DREAMPLACE.value)


class _Params(SimpleNamespace):
    """Only replace the native parameter container. Run the real profile resolver."""

    def fromJson(self, config: dict) -> None:
        vars(self).update(config)


def _runtime(ws: Workspace, step: EccStep, mode: DreamplaceRunMode) -> dict:
    module = DreamplaceModule(ws, step, None, None, None, None, None)
    return vars(module._build_params(_Params, mode=mode))


@pytest.mark.parametrize(
    "field,edits",
    [
        ("target_density", (0.63, 0.58)),
        ("stop_overflow", (0.073, 0.082)),
        ("cell_padding_sites", (4, 3)),
        ("routability_opt_flag", (0, 1)),
        ("get_congestion_map", (1, 0)),
    ],
)
def test_placement_override_shadows_then_restores_template(workspace, field, edits):
    """Observe the unedited template, explicit edit, runtime input and unset."""
    step = _dreamplace_step(workspace)
    schema = _schema(f"place.{field}")
    key = step_key(PLACEMENT, schema.param)
    baseline = json_read_strict(workspace.config["dreamplace"])
    original = workspace_param_value(workspace, schema, step=PLACEMENT)
    assert (
        json_read_strict(write_step_config(workspace, step))[field] == original == baseline[field]
    )
    override = next(value for value in edits if value != original)

    parsed, errors = parse_cli_overrides([f"{key}={override}"], workspace.pdk.name)
    assert not errors and parsed == {key: override}
    update_workspace_param_value(workspace, schema, parsed[key], step=PLACEMENT)
    _refresh(workspace)
    assert json_read_strict(workspace.config["dreamplace"])[field] == original
    assert json_read_strict(write_step_config(workspace, step))[field] == override
    assert _runtime(workspace, step, DreamplaceRunMode.PLACEMENT)[field] == override

    assert unset_workspace_param(workspace, schema, step=PLACEMENT) == (original, PLACEMENT)
    _refresh(workspace)
    assert json_read_strict(write_step_config(workspace, step))[field] == original


@pytest.mark.parametrize("enabled", [0, 1])
def test_routability_runtime_flags_are_config_driven(workspace, enabled):
    """Placement respects both switches together, independently of geometry defaults."""
    step = _dreamplace_step(workspace)
    path = write_step_config(workspace, step)
    settings = {"routability_opt_flag": enabled, "get_congestion_map": enabled}
    assert json_write(path, json_read_strict(path) | settings)
    runtime = _runtime(workspace, step, DreamplaceRunMode.PLACEMENT)
    assert {name: runtime[name] for name in settings} == settings


@pytest.mark.parametrize("bottom,top,fanout", [("MET3", "MET5", 91), ("MET2", "MET6", 47)])
def test_routing_and_fanout_reach_all_consumers(workspace, bottom, top, fanout):
    overrides = {"route.bottom_layer": bottom, "route.top_layer": top, "cts.max_fanout": fanout}
    for key, value in overrides.items():
        update_workspace_param_value(workspace, _schema(key), value)
    _refresh(workspace)
    routing = json_read_strict(workspace.config["routing"])["RT"]
    db = json_read_strict(workspace.config["db"])["LayerSettings"]
    cts = json_read_strict(workspace.config["cts"])
    step = _dreamplace_step(workspace)
    placement = json_read_strict(write_step_config(workspace, step))
    assert (
        db["routing_layer_1st"],
        routing["-bottom_routing_layer"],
        routing["-top_routing_layer"],
        placement["gpugr_bottom_routing_layer"],
        placement["gpugr_top_routing_layer"],
        cts["max_fanout"],
    ) == (bottom, bottom, top, bottom, top, fanout)


@pytest.mark.parametrize("frequency", [137.5, 211])
def test_frequency_reaches_yosys(workspace, frequency):
    schema = _schema("design.frequency_mhz")
    assert isinstance(schema.maps_to, str) and schema.maps_to in workspace.parameters.data
    update_workspace_param_value(workspace, schema, frequency)
    _refresh(workspace)
    step = yosys.build_step(
        workspace, StepEnum.SYNTHESIS.value, None, workspace.design.origin_verilog
    )
    script = yosys.generate_global_var_tcl(workspace, step)
    assert f"set clk_freq_mhz {frequency}" in script.splitlines()


@pytest.mark.parametrize("source", ["direct", "parameter", "design", "both", "native", "missing"])
def test_yosys_external_filelist_selection(workspace, tmp_path, source):
    """Design input wins over the optional file_list parameter. Plain .v lists expand."""
    rtl = workspace.design.origin_verilog
    assert rtl is not None
    step = yosys.build_step(workspace, StepEnum.SYNTHESIS.value, None, rtl)
    verilog = tmp_path / "from_list.v"
    verilog.write_text("module from_list; endmodule\n")
    sv = tmp_path / "from_list.sv"
    sv.write_text("module from_list; endmodule\n")
    parameter, design = tmp_path / "fallback.f", tmp_path / "sources"
    parameter.write_text(f"{sv}\n")
    design.write_text(f"{verilog.name if source == 'native' else sv.name}\n")
    if source in {"parameter", "both"}:
        workspace.parameters.data["file_list"] = str(parameter)
    if source in {"design", "both", "native"}:
        workspace.design.input_filelist = design
    if source == "missing":
        workspace.parameters.data["file_list"] = str(tmp_path / "absent.f")

    filelist = source not in {"direct", "missing"}
    selected = (parameter if source == "parameter" else design) if filelist else rtl
    assert yosys.synthesis_rtl(workspace, step) == selected
    assert yosys.synthesis_reads_filelist(workspace, selected) is filelist
    script = yosys.generate_global_var_tcl(workspace, step)
    slang = filelist and source != "native"
    assert step.data.requires_slang is slang
    inputs = [
        line for line in script.splitlines() if line.startswith(("set rtl_file ", "set filelist "))
    ]
    if slang:
        assert inputs == [f"set filelist {selected}"]
    else:
        assert inputs == [f"set rtl_file [list {verilog if source == 'native' else rtl}]"]


@pytest.mark.parametrize("mode", GEOMETRY, ids=lambda mode: mode.value)
def test_geometry_modes_force_timing_off_in_step_and_runtime(workspace, mode):
    step = _dreamplace_step(workspace, mode.value)
    path = write_step_config(workspace, step)
    config = json_read_strict(path)
    disabled = dict.fromkeys(TIMING_FLAGS, 0)
    assert {name: config[name] for name in TIMING_FLAGS} == disabled
    # Deliberately oppose the forced settings to exercise the runtime guard
    # independently of the writer's correct output.
    config.update(dict.fromkeys(TIMING_FLAGS, 1))
    assert json_write(path, config)
    runtime = _runtime(workspace, step, mode)
    assert {name: runtime[name] for name in TIMING_FLAGS} == disabled


def test_symbolic_propagation_through_real_patches():
    """Find a value for which the production patch loses or swaps a setting."""
    density, overflow = Real("density"), Real("overflow")
    padding, routability, fanout = Int("padding"), Int("routability"), Int("fanout")
    bottom, top, frequency = String("bottom"), String("top"), Real("frequency")
    placement = {
        "target_density": density,
        "stop_overflow": overflow,
        "cell_padding_sites": padding,
        "routability_opt_flag": routability,
    }
    resolved = []
    for name, value in {
        "design.frequency_mhz": frequency,
        "route.bottom_layer": bottom,
        "route.top_layer": top,
        "cts.max_fanout": fanout,
        **{f"place.{field}": arg for field, arg in placement.items()},
    }.items():
        schema = _schema(name)
        step = PLACEMENT if is_step_scoped(schema) else None
        resolved.append(ResolvedParam(name, value, schema.default, "cli", schema, step))

    backend = build_backend_overrides(resolved)
    patch = build_config_overrides(resolved)
    payload = {CONFIG_OVERRIDES_KEY: patch, STEP_PARAMS_KEY: build_step_params(resolved)}
    view = step_parameter_view(payload, PLACEMENT)
    base = {field: Const(f"template_{field}", arg.sort()) for field, arg in placement.items()}
    final = apply_direct_config_overrides(apply_parameter_overrides(base, view), view)
    solver = Solver()
    # Witness that an unpatched template could disagree with the explicit edits.
    assert solver.check(Or(*(base[key] != arg for key, arg in placement.items()))) == sat
    counterexample = Or(
        backend["frequency_max"] != frequency,
        patch["cts"]["max_fanout"] != fanout,
        patch["db"]["LayerSettings"]["routing_layer_1st"] != bottom,
        patch["routing"]["RT"]["-bottom_routing_layer"] != bottom,
        patch["routing"]["RT"]["-top_routing_layer"] != top,
        final["gpugr_bottom_routing_layer"] != bottom,
        final["gpugr_top_routing_layer"] != top,
        *(final[key] != arg for key, arg in placement.items()),
    )
    assert solver.check(counterexample) == unsat


@pytest.mark.parametrize("mode", [DreamplaceRunMode.PLACEMENT, *GEOMETRY], ids=lambda m: m.value)
def test_symbolic_timing_flags_are_forced_only_in_geometry_modes(mode):
    flags = {field: Int(field) for field in TIMING_FLAGS}
    result = force_mode_config(dict(flags), mode)
    expected = flags if mode == DreamplaceRunMode.PLACEMENT else dict.fromkeys(TIMING_FLAGS, 0)
    solver = Solver()
    for flag in flags.values():
        solver.add(Or(flag == 0, flag == 1))
    assert solver.check() == sat
    assert solver.check(Or(*(result[key] != expected[key] for key in TIMING_FLAGS))) == unsat
