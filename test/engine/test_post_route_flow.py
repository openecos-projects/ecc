import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.data.handshake.inputs import step_inputs
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.step.input_bindings import database_arguments
from chipcompiler.engine.step.worker.runner import _build_requested_step
from chipcompiler.rtl2gds import build_flow_range
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.tools.chain import build_workspace_step_for_info, iter_workspace_steps
from chipcompiler.tools.ecc.builder import build_step as build_ecc_step
from chipcompiler.tools.kepler_formal.builder import build_step as build_kepler_step
from chipcompiler.tools.yosys.builder import build_step as build_yosys_step
from chipcompiler.utility import json_write
from test.flow_fixture import current_flow_document, step_fields


def test_routed_database_and_lec_reference_are_wired_separately(tmp_path):
    physical = tmp_path / "design.edb"
    golden = tmp_path / "reference.v"
    assert database_arguments("kepler_formal", golden, physical) == {
        "input_db": physical,
        "golden_verilog": golden,
    }
    assert database_arguments("kepler_formal", physical, physical) == {
        "input_db": physical,
        "golden_verilog": None,
    }


def _build_lec_flow(tmp_path, design, records):
    workspace = Workspace(directory=tmp_path, design=design)
    path = tmp_path / "flow.json"
    workspace.flow.path = path
    json_write(path, current_flow_document(records))
    flow = EngineFlow(workspace)
    flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
    return flow


@pytest.mark.parametrize("reference", ["design.v", "design.f", "filelist"])
def test_synthesis_lec_keeps_rtl_reference_in_execution_and_inspection(tmp_path, reference):
    rtl = tmp_path / "design.v"
    rtl.write_text("module gcd(); endmodule\n")
    golden = tmp_path / reference
    design = OriginDesign(name="gcd", top_module="gcd", origin_verilog=rtl)
    if golden != rtl:
        golden.write_text(f"{rtl}\n")
        design.input_filelist = golden
    flow = _build_lec_flow(
        tmp_path,
        design,
        [
            {"name": "synthesis", "tool": "yosys", "state": "Unstart"},
            {"name": "lec@synthesis", "tool": "kepler_formal", "state": "Unstart"},
        ],
    )
    workspace = flow.workspace
    synthesis, lec = flow.workspace_steps
    records = workspace.flow.steps()
    inspected = build_workspace_step_for_info(workspace, records[1], synthesis)
    _, (_, projected) = iter_workspace_steps(workspace)
    request = build_step_request(tmp_path, records, lec, attempt_id="lec", layout_image=False)
    worker = _build_requested_step(workspace, request)

    for step in (lec, inspected, projected, worker):
        assert step is not None
        inputs = step_inputs(step)
        assert (inputs.design.verilog, inputs.golden_verilog, inputs.design.db) == (
            synthesis.output.verilog,
            golden,
            None,
        )
    assert database_arguments("kepler_formal", golden, None) == {
        "input_db": None,
        "golden_verilog": golden,
    }


def test_post_route_lec_reads_physical_inputs_through_harden(tmp_path):
    golden = tmp_path / "reference.v"
    flow = _build_lec_flow(
        tmp_path,
        OriginDesign(name="gcd", golden_verilog=golden),
        [
            {"name": "filler", "tool": "ecc", "state": "Unstart"},
            {"name": "harden", "tool": "ecc", "state": "Unstart"},
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "input_step": "harden",
                "state": "Unstart",
            },
        ],
    )
    filler, harden, lec = flow.workspace_steps
    assert filler.output.db != harden.output.db
    assert (lec.input.db, lec.input.gate_verilog, lec.input.golden_verilog) == (
        filler.output.db,
        filler.output.verilog,
        golden,
    )


@pytest.mark.parametrize("skip", [(), ("post_route_lec",)])
@pytest.mark.parametrize("golden_source", ["default", "design", "step"])
@pytest.mark.parametrize("with_synthesis", [False, True])
def test_post_route_flow_preserves_physical_inputs_and_sta_parasitics(
    tmp_path, monkeypatch, skip, golden_source, with_synthesis
):
    import chipcompiler.tools as tools

    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            top_module="gcd",
            origin_def=tmp_path / "origin.def",
            origin_verilog=tmp_path / "origin.v",
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name.value,
                "tool": tool,
                "state": state.value,
                **step_fields(name.value, tool),
            }
            for name, tool, state in build_flow_range("routing", "harden", skip=skip)
        ],
    }
    workspace.flow.path = tmp_path / "flow.json"
    if with_synthesis:
        workspace.flow.data["steps"].insert(
            0,
            {
                "name": StepEnum.SYNTHESIS.value,
                "tool": "yosys",
                "state": "Unstart",
                **step_fields(StepEnum.SYNTHESIS.value, "yosys"),
            },
        )
    if golden_source != "default":
        workspace.design.golden_verilog = tmp_path / "design_golden.v"
    if golden_source == "step":
        for entry in workspace.flow.data["steps"]:
            if entry["name"] == "post_route_lec":
                entry["info"] = {"golden_verilog": str(tmp_path / "step_golden.v")}
    assert workspace.flow.path is not None
    json_write(workspace.flow.path, workspace.flow.data)

    def create_step(workspace, step, eda, input_def, input_verilog, input_db=None, **kwargs):
        builders = {
            "ecc": build_ecc_step,
            "kepler_formal": build_kepler_step,
            "yosys": build_yosys_step,
        }
        result = builders[eda](
            workspace=workspace,
            step_name=step,
            input_def=input_def,
            input_verilog=input_verilog,
            input_db=input_db,
            **({"golden_verilog": kwargs["golden_verilog"]} if "golden_verilog" in kwargs else {}),
        )
        if step == StepEnum.RCX.value:
            result.output.spef = [tmp_path / "gcd.spef"]
        return result

    monkeypatch.setattr(tools, "create_step", create_step)
    flow = EngineFlow(workspace=workspace)
    flow.create_step_workspaces()
    steps = {step.name: step for step in flow.workspace_steps}

    filler = steps["filler"]
    for current_name in ("lvs", "drc", "rcx", "sta", "power_analysis", "harden"):
        current = steps[current_name]
        assert (current.input.def_, current.input.verilog, current.input.db) == (
            filler.output.def_,
            filler.output.verilog,
            filler.output.db,
        )
    assert (
        steps["antenna_check"].input.def_,
        steps["antenna_check"].input.verilog,
        steps["antenna_check"].input.db,
    ) == (filler.output.def_, filler.output.verilog, filler.output.db)
    assert (steps["emir"].input.def_, steps["emir"].input.verilog, steps["emir"].input.db) == (
        filler.output.def_,
        filler.output.verilog,
        filler.output.db,
    )

    # Read-only workspace projections must use the same bypass as execution.
    projected = {entry["name"]: step for entry, step in iter_workspace_steps(workspace)}
    for name in ("lvs", "drc", "rcx", "sta", "power_analysis", "emir", "harden"):
        projected_step = projected[name]
        assert projected_step is not None
        ledger_step = steps[name]
        assert ledger_step is not None
        assert projected_step.input.def_ == ledger_step.input.def_
    sta_step = steps["sta"]
    assert sta_step is not None
    assert sta_step.output.spef == steps["rcx"].output.spef
    if not skip:
        lec = steps["post_route_lec"]
        assert lec is not None
        default_golden = (
            steps[StepEnum.SYNTHESIS.value].output.verilog
            if with_synthesis
            else workspace.design.origin_verilog
        )
        expected_golden = {
            "default": default_golden,
            "design": workspace.design.golden_verilog,
            "step": tmp_path / "step_golden.v",
        }[golden_source]
        assert (lec.input.gate_verilog, lec.input.golden_verilog) == (
            filler.output.verilog,
            expected_golden,
        )
        request = build_step_request(
            tmp_path, workspace.flow.steps(), lec, attempt_id="lec", layout_image=False
        )
        worker = _build_requested_step(workspace, request)
        assert filler.output.db == filler.directory / "output/design.edb"
        assert lec.input.db == request.inputs.design.db == filler.output.db
        assert request.inputs.golden_verilog == expected_golden
        inspected = projected["post_route_lec"]
        assert inspected is not None
        assert step_inputs(worker) == step_inputs(inspected) == request.inputs


def test_loading_existing_workspace_preserves_persisted_post_route_order(tmp_path):
    names = [
        "routing",
        "filler",
        "rcx",
        "sta",
        "power_analysis",
        "lvs",
        "post_route_lec",
        "drc",
        "harden",
    ]
    ledger = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": "kepler_formal" if name == "post_route_lec" else "ecc",
                "state": "Success",
                **step_fields(name, "kepler_formal" if name == "post_route_lec" else "ecc"),
            }
            for name in names
        ],
    }
    workspace = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    assert workspace.flow.path is not None
    json_write(workspace.flow.path, ledger)

    flow = EngineFlow(workspace=workspace)

    assert [step["name"] for step in flow.workspace.flow.steps()] == names


@pytest.mark.parametrize("golden_source", ["default", "design"])
def test_an_inserted_lec_checks_its_steps_netlist_and_stays_out_of_the_chain(
    tmp_path, monkeypatch, golden_source
):
    import chipcompiler.tools as tools

    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd", origin_verilog=tmp_path / "origin.v"),
    )
    if golden_source == "design":
        workspace.design.golden_verilog = tmp_path / "design_golden.v"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": str(getattr(name, "value", name)),
                "tool": tool,
                "state": state.value,
                **step_fields(str(getattr(name, "value", name)), tool),
            }
            for name, tool, state in build_flow_range(
                "synthesis", "legalization", insert=("lec@cts",)
            )
        ],
    }
    flow_path = tmp_path / "flow.json"
    workspace.flow.path = flow_path
    json_write(flow_path, workspace.flow.data)

    def create_step(workspace, step, eda, input_def, input_verilog, input_db=None, **kwargs):
        # Non-LEC steps only need their output paths: the ECC builder makes them.
        builder = {"kepler_formal": build_kepler_step, "yosys": build_yosys_step}.get(
            eda, build_ecc_step
        )
        return builder(
            workspace=workspace,
            step_name=step,
            input_def=input_def,
            input_verilog=input_verilog,
            input_db=input_db,
            **({"golden_verilog": kwargs["golden_verilog"]} if "golden_verilog" in kwargs else {}),
        )

    monkeypatch.setattr(tools, "create_step", create_step)
    flow = EngineFlow(workspace=workspace)
    flow.create_step_workspaces()
    steps = {step.name: step for step in flow.workspace_steps}

    cts, lec = steps["cts"], steps["lec@cts"]
    golden = {
        "default": steps[StepEnum.SYNTHESIS.value].output.verilog,
        "design": workspace.design.golden_verilog,
    }[golden_source]
    assert (lec.input.gate_verilog, lec.input.golden_verilog) == (cts.output.verilog, golden)
    assert (steps["legalization"].input.def_, steps["legalization"].input.verilog) == (
        cts.output.def_,
        cts.output.verilog,
    )
