import json
from copy import deepcopy
from pathlib import Path

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import (
    StepEnum,
    create_workspace,
    load_workspace,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.workspace import (
    Flow,
)
from chipcompiler.utility import json_read
from test.data._workspace_helpers import (
    _create_loaded_ics55_workspace,
)
from test.flow_fixture import step_fields


def test_flow_has_step_uses_cached_data_and_path(tmp_path):
    steps: list[FlowStepEntry] = [
        {
            "name": StepEnum.SYNTHESIS.value,
            "tool": "yosys",
            "state": "Unstart",
            **step_fields(StepEnum.SYNTHESIS.value, "yosys"),
        },
        {
            "name": StepEnum.FLOORPLAN.value,
            "tool": "ecc",
            "state": "Unstart",
            **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
        },
    ]
    flow = Flow(data={"schema_version": 3, "steps": steps})
    assert flow.has_step(StepEnum.SYNTHESIS)
    assert flow.has_step("synthesis", "yosys")
    assert not flow.has_step(StepEnum.SYNTHESIS, "ecc")
    floorplan = flow.get_step(StepEnum.FLOORPLAN)
    assert floorplan is not None
    assert floorplan["tool"] == "ecc"
    assert flow.get_step(StepEnum.PLACEMENT) is None

    path = tmp_path / "flow.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": StepEnum.FLOORPLAN.value,
                        "tool": "ecc",
                        "state": "Unstart",
                        **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = Flow(path=path)
    assert loaded.has_step(StepEnum.FLOORPLAN)
    assert not loaded.has_step(StepEnum.SYNTHESIS)


def test_create_workspace_returns_path_fields_and_persists_string_paths(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=workspace_dir,
        origin_def="",
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters={**default_ics55_parameters, "config_overrides": {"cts": {"max_fanout": 37}}},
        pdk_root=pdk_root,
    )
    assert workspace is not None

    assert workspace is not None
    assert workspace.directory == workspace_dir.resolve()
    assert isinstance(workspace.directory, Path)
    assert isinstance(workspace.design.origin_verilog, Path)
    assert workspace.design.origin_def is None
    assert isinstance(workspace.flow.path, Path)
    assert isinstance(workspace.parameters.path, Path)
    assert all(isinstance(path, Path) for path in workspace.config.values())
    assert workspace.config["macro_location"].is_file()
    assert not (workspace_dir / "home" / "home.json").exists()
    assert not (workspace_dir / "home" / "home.json.lock").exists()

    cts = json_read(workspace.config[StepEnum.CTS.value])
    assert cts["max_fanout"] == 37
    assert cts["buffer_type"] == workspace.pdk.buffers

    from chipcompiler.engine.workspace.configuration import (
        build_workspace_configuration_projection,
    )

    projection = build_workspace_configuration_projection(workspace)
    assert projection["workspaceSpec"]["inputMode"] == "rtl"
    assert projection["workspaceSpec"]["inputs"] == [
        {"inputId": "rtl", "role": "rtl"},
        {"inputId": "sdc", "role": "sdc"},
    ]
    assert projection == build_workspace_configuration_projection(load_workspace(workspace_dir))


def test_create_workspace_rejects_existing_non_empty_directory(tmp_path):
    workspace_dir = tmp_path / "workspace"
    (workspace_dir / "home").mkdir(parents=True)
    (workspace_dir / "home" / "params.toml").write_text("schema_version = 4\n")

    workspace = create_workspace(
        directory=workspace_dir,
        origin_def="",
        origin_verilog="",
        pdk="ics55",
        parameters={},
    )
    assert workspace is None


def test_create_workspace_persists_dynamic_flow_steps(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    netlist_path = tmp_path / "gcd.v"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=netlist_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={
            "schema_version": 3,
            "start_step": "placement",
            "end_step": "drc",
            "steps": ["placement", "cts", "legalization", "routing", "drc"],
        },
    )
    assert workspace is not None

    assert workspace is not None
    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert [step["name"] for step in flow_data["steps"]] == [
        "placement",
        "diff_sizing",
        "cts",
        "legalization",
        "timing_optimization",
        "routing",
        "filler",
        "lvs",
        "drc",
    ]
    assert [step["tool"] for step in flow_data["steps"]] == [
        "dreamplace",
        "dreamplace",
        "ecc",
        "dreamplace",
        "sizer",
        "ecc",
        "ecc",
        "ecc",
        "ecc",
    ]
    assert all(step["state"] == "Unstart" for step in flow_data["steps"])
    assert all(step["runtime"] == "" for step in flow_data["steps"])
    assert all(step["peak memory (mb)"] == 0 for step in flow_data["steps"])


def test_create_workspace_copies_external_lec_and_sta_inputs(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    netlist = tmp_path / "gcd.v"
    golden = tmp_path / "gcd_golden.v"
    spef = tmp_path / "gcd.spef"
    netlist.write_text("module gcd; endmodule\n")
    golden.write_text("module gcd; endmodule\n")
    spef.write_text('*SPEF "IEEE 1481-1998"\n')

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=workspace_dir,
        origin_def="",
        origin_verilog=netlist,
        golden_verilog=golden,
        spef=spef,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={"start_step": "post_route_lec", "end_step": "post_route_lec"},
    )
    assert workspace is not None

    assert workspace is not None
    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert flow_data["steps"][0]["info"]["golden_verilog"] == str(
        workspace_dir / "origin" / "golden_gcd_golden.v"
    )
    assert (workspace_dir / "origin" / "gcd.spef").is_file()


def test_load_workspace_keeps_golden_prefixed_primary_netlist(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    # A primary netlist whose name starts with golden_ must keep its role:
    # creation never declared a golden netlist, and the persisted flow
    # ledger says so.
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "golden_gcd.v"
    rtl_path.write_text("module gcd; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def="",
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters=deepcopy(default_ics55_parameters),
        pdk_root=pdk_root,
        flow_config={"start_step": "synthesis", "end_step": "post_floorplan"},
    )

    loaded = load_workspace(str(workspace_dir))
    assert loaded is not None
    assert loaded.design.origin_verilog == workspace_dir / "origin" / "golden_gcd.v"
    assert loaded.design.golden_verilog is None


def test_load_workspace_restores_golden_from_persisted_flow_info(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    netlist = tmp_path / "gcd.v"
    golden = tmp_path / "gcd_golden.v"
    netlist.write_text("module gcd; endmodule\n")
    golden.write_text("module gcd; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def="",
        origin_verilog=netlist,
        golden_verilog=golden,
        pdk="ics55",
        parameters=deepcopy(default_ics55_parameters),
        pdk_root=pdk_root,
        flow_config={
            "start_step": "post_route_lec",
            "end_step": "post_route_lec",
            "skip_steps": [],
        },
    )

    loaded = load_workspace(str(workspace_dir))
    assert loaded is not None
    assert loaded.design.origin_verilog == workspace_dir / "origin" / "gcd.v"
    assert loaded.design.golden_verilog == workspace_dir / "origin" / "golden_gcd_golden.v"


def test_create_workspace_non_contiguous_flow_seeds_both_stores_contiguous(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters, caplog
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    netlist_path = tmp_path / "gcd.v"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    with caplog.at_level("WARNING"):
        workspace = create_workspace(
            directory=workspace_dir,
            origin_def=def_path,
            origin_verilog=netlist_path,
            pdk="ics55",
            parameters=default_ics55_parameters,
            pdk_root=pdk_root,
            flow_config={"schema_version": 3, "steps": ["synthesis", "placement", "cts"]},
        )
    assert workspace is not None

    assert workspace is not None
    # Both stores carry the same contiguous first..last range.
    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert [step["name"] for step in flow_data["steps"]] == [
        "synthesis",
        "pre_floorplan",
        "macro_placement",
        "post_floorplan",
        "preplace",
        "placement",
        "diff_sizing",
        "cts",
    ]
    assert workspace.parameters.data["_flow"] == {"start": "synthesis", "end": "cts"}
    assert any("non-contiguous" in record.message for record in caplog.records)


def test_create_workspace_derives_dynamic_flow_from_boundaries(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    netlist_path = tmp_path / "gcd.v"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=netlist_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={
            "start_step": "placement",
            "end_step": "harden",
        },
    )

    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert [step["name"] for step in flow_data["steps"]] == [
        "placement",
        "diff_sizing",
        "cts",
        "legalization",
        "timing_optimization",
        "routing",
        "filler",
        "lvs",
        "drc",
        "antenna_check",
        "post_route_lec",
        "rcx",
        "sta",
        "power_analysis",
        "emir",
        "harden",
    ]


def test_create_workspace_selects_post_route_lec_with_its_formal_tool(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    steps = ["lvs", "drc", "post_route_lec"]
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    netlist_path = tmp_path / "gcd.v"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=netlist_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={
            "schema_version": 3,
            "start_step": "lvs",
            "end_step": steps[-1],
            "steps": steps,
        },
    )

    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert [(step["name"], step["tool"]) for step in flow_data["steps"]] == [
        ("lvs", "ecc"),
        ("drc", "ecc"),
        ("antenna_check", "ecc"),
        ("post_route_lec", "kepler_formal"),
    ]


def test_create_workspace_from_step_output_copies_only_origin_inputs_and_rebuilds_flow(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    source_workspace = tmp_path / "source"
    floorplan_output = source_workspace / "floorplan_ecc" / "output"
    floorplan_output.mkdir(parents=True)
    source_process_dir = source_workspace / "legalization_dreamplace"
    source_process_dir.mkdir()
    (source_process_dir / "checklist.json").write_text('{"state":"success"}\n')
    (source_workspace / "home").mkdir()
    (source_workspace / "home" / "flow.json").write_text('{"steps":[{"state":"Success"}]}\n')
    def_path = floorplan_output / "gcd_Floorplan.def.gz"
    def_path.write_text("def from floorplan\n")
    netlist_path = floorplan_output / "gcd_Floorplan.v.gz"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    sdc_path = source_workspace / "origin" / "gcd.sdc"
    sdc_path.parent.mkdir()
    sdc_path.write_text(SDC_INPUT_TEMPLATE)

    workspace_dir = tmp_path / "ws_0008"
    workspace = create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=netlist_path,
        sdc=sdc_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={
            "start_step": "placement",
            "end_step": "legalization",
        },
    )
    assert workspace is not None

    assert workspace is not None
    assert (workspace_dir / "origin" / "gcd_Floorplan.def.gz").read_text() == "def from floorplan\n"
    assert "module gcd" in (workspace_dir / "origin" / "gcd_Floorplan.v.gz").read_text()
    assert (workspace_dir / "origin" / "gcd.sdc").read_text() == sdc_path.read_text()
    assert not (workspace_dir / "floorplan_ecc").exists()
    assert not (workspace_dir / "legalization_dreamplace").exists()

    flow_data = json_read(workspace_dir / "home" / "flow.json")
    assert [step["name"] for step in flow_data["steps"]] == [
        "placement",
        "diff_sizing",
        "cts",
        "legalization",
    ]
    assert all(step["state"] == "Unstart" for step in flow_data["steps"])
    assert all(step["runtime"] == "" for step in flow_data["steps"])
    assert all(step["peak memory (mb)"] == 0 for step in flow_data["steps"])


def test_build_flow_for_dynamic_workspace_initializes_step_metadata_files(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    def_path = tmp_path / "gcd_floorplan.def.gz"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    netlist_path = tmp_path / "gcd_floorplan.v.gz"
    netlist_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=netlist_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
        flow_config={
            "start_step": "cts",
            "end_step": "cts",
        },
    )
    assert workspace is not None

    from chipcompiler.engine.step.chain import build_flow_for_workspace

    build_flow_for_workspace(workspace)

    step_dir = StepDirectories.at(workspace_dir).path("cts")
    assert step_dir.name == "01_cts_ecc"
    step_subflow = json_read(step_dir / "subflow.json")
    step_checklist = json_read(step_dir / "checklist.json")
    home_checklist = json_read(workspace_dir / "home" / "checklist.json")

    assert [step["name"] for step in step_subflow["steps"]] == [
        "load data",
        "run CTS",
        "save data",
        "analysis",
    ]
    assert all(step["state"] == "Unstart" for step in step_subflow["steps"])
    assert step_checklist["schema_version"] == 3
    assert step_checklist["kind"] == "signoff_checklist"
    # Before CTS runs, the design it hands on does not exist yet.
    assert [(item["id"], item["state"]) for item in step_checklist["checklist"]] == [
        ("artifact.cts.def", "failed"),
        ("artifact.cts.verilog", "failed"),
    ]
    assert home_checklist["schema_version"] == 3
    assert home_checklist["kind"] == "signoff_checklist"
    flow_items = {item["id"]: item for item in home_checklist["checklist"]}
    assert "flow.routing.completed" not in flow_items
    assert home_checklist["status"] == "blocked"


def test_load_workspace_restores_path_fields_from_existing_json(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
    )

    loaded = load_workspace(workspace_dir)
    assert loaded is not None

    assert loaded is not None
    assert loaded.directory == workspace_dir.resolve()
    assert loaded.design.origin_verilog == workspace_dir.resolve() / "origin" / "gcd.v"
    assert loaded.design.origin_def == workspace_dir.resolve() / "origin" / "gcd.def"
    assert loaded.flow.path == workspace_dir.resolve() / "home" / "flow.json"
    assert loaded.parameters.path == workspace_dir.resolve() / "home" / "params.toml"
    assert all(isinstance(path, Path) for path in loaded.config.values())


def test_load_workspace_restores_systemverilog_origin(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.sv"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    def_path = tmp_path / "gcd.def"
    def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=workspace_dir,
        origin_def=def_path,
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=pdk_root,
    )

    loaded = load_workspace(workspace_dir, read_only=True)

    assert loaded is not None
    assert loaded.design.origin_verilog == workspace_dir.resolve() / "origin" / "gcd.sv"


def test_worker_can_hydrate_while_parent_owns_workspace_lock(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    import subprocess
    import sys

    from chipcompiler.utility.workspace_lock import workspace_lock

    workspace_dir, _workspace = _create_loaded_ics55_workspace(
        tmp_path, "workspace", minimal_ics55_pdk_factory, default_ics55_parameters
    )
    with workspace_lock(workspace_dir):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from chipcompiler.data import load_workspace; "
                "assert load_workspace(sys.argv[1], read_only=True) is not None",
                str(workspace_dir),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    assert completed.returncode == 0, completed.stderr


def test_derived_snapshot_inputs_bind_to_final_workspace(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    from chipcompiler.engine.snapshot.store import (
        create_engineering_snapshot,
        read_engineering_snapshot_from_directory,
    )
    from chipcompiler.engine.workspace.derive import derive_workspace

    source, workspace = _create_loaded_ics55_workspace(
        tmp_path, "workspace", minimal_ics55_pdk_factory, default_ics55_parameters
    )
    from chipcompiler.engine.workspace.reset import build_flow_for_workspace

    engine_flow = build_flow_for_workspace(workspace)
    assert engine_flow.save()
    create_engineering_snapshot(workspace)
    original = (source / "home/engineering-snapshot.json").read_bytes()
    target = tmp_path / "derived"

    derive_workspace(source, target)

    snapshot = read_engineering_snapshot_from_directory(target)
    inputs = snapshot["workspaceBindings"]["inputs"]
    assert inputs
    for path in inputs.values():
        assert Path(path).is_relative_to(target)
        assert Path(path).is_file()
    assert ".staging-" not in json.dumps(snapshot)
    assert (source / "home/engineering-snapshot.json").read_bytes() == original
