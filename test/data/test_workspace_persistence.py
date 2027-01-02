import json
from pathlib import Path

import pytest

import chipcompiler.data as data_api
import chipcompiler.data.workspace as workspace_data
from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import (
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    StepEnum,
    create_workspace,
    load_workspace,
)
from chipcompiler.data.workspace import (
    Workspace,
    build_workspace_config_paths,
    prepare_workspace_for_rerun,
)
from chipcompiler.utility import json_read, json_write
from test.data._workspace_helpers import (
    _read_parameters,
    _write_parameters,
)
from test.flow_fixture import step_fields

EXPECTED_WORKSPACE_CONFIG_FILENAMES = {
    "db": "db_ecc.json",
    StepEnum.CTS.value: "cts_ecc.json",
    StepEnum.DRC.value: "drc_ecc.json",
    StepEnum.FLOORPLAN.value: "floorplan_ecc.json",
    "macro_location": "macro_location.tcl",
    StepEnum.ROUTING.value: "routing_ecc.json",
    StepEnum.FILLER.value: "filler_ecc.json",
    StepEnum.RCX.value: "rcx_ecc.json",
    StepEnum.STA.value: "sta_ecc.json",
    "optimization": "optimization.json",
    StepEnum.EMIR.value: "emir_ecc.json",
    "placeopt": "placement.json",
}


def test_build_workspace_config_paths_returns_path_objects(tmp_path):
    workspace = Workspace(directory=tmp_path / "workspace")

    paths = build_workspace_config_paths(workspace)

    assert paths["dir"] == tmp_path / "workspace" / "config"
    assert paths["db"] == tmp_path / "workspace" / "config" / "db_ecc.json"
    assert all(isinstance(path, Path) for path in paths.values())


def test_workspace_config_paths_match_build_workspace_config_paths(tmp_path):
    workspace_dir = tmp_path / "workspace"

    paths = data_api.workspace_config_paths(workspace_dir)
    existing = build_workspace_config_paths(Workspace(directory=workspace_dir))

    assert paths == existing
    assert paths["dir"] == workspace_dir / "config"
    assert set(paths) == {"dir", *EXPECTED_WORKSPACE_CONFIG_FILENAMES}
    assert all(isinstance(path, Path) for path in paths.values())
    for config_key, filename in EXPECTED_WORKSPACE_CONFIG_FILENAMES.items():
        assert paths[config_key] == workspace_dir / "config" / filename


def test_workspace_config_path_handles_known_and_unknown_keys(tmp_path):
    workspace_dir = tmp_path / "workspace"

    assert data_api.workspace_config_key_path(str(workspace_dir), "db") == (
        workspace_dir / "config" / "db_ecc.json"
    )
    assert data_api.workspace_config_key_path(workspace_dir, StepEnum.FILLER.value) == (
        workspace_dir / "config" / "filler_ecc.json"
    )
    assert data_api.workspace_config_key_path(workspace_dir, StepEnum.PLACEMENT.value) is None
    assert data_api.workspace_config_key_path(workspace_dir, "legalization") is None
    assert data_api.workspace_config_key_path(workspace_dir, "unknown") is None
    for legacy_key in ("dreamplace", "sizer"):
        assert data_api.workspace_config_key_path(workspace_dir, legacy_key) == (
            workspace_dir / "config" / f"{legacy_key}_ecc.json"
        )


def test_step_config_keys_return_workspace_config_keys():
    assert data_api.step_config_keys("cts", "ecc") == ("db", StepEnum.CTS.value)
    assert data_api.step_config_keys(StepEnum.PRE_FLOORPLAN, "ecc") == (
        "db",
        StepEnum.FLOORPLAN.value,
        StepEnum.ROUTING.value,
    )
    assert data_api.step_config_keys(StepEnum.MACRO_PLACEMENT, "ecc") == (
        "db",
        StepEnum.FLOORPLAN.value,
        StepEnum.ROUTING.value,
        "macro_location",
    )
    assert data_api.step_config_keys(StepEnum.MACRO_PLACEMENT, "dreamplace") == (
        "dreamplace",
        "macro_location",
    )
    assert data_api.step_config_keys(StepEnum.POST_FLOORPLAN, "ecc") == (
        "db",
        StepEnum.FLOORPLAN.value,
        StepEnum.ROUTING.value,
        "macro_location",
    )
    assert data_api.step_config_keys("placement", "ecc") == ("db",)
    assert data_api.step_config_keys(StepEnum.PLACEMENT, "ecc") == ("db",)
    assert data_api.step_config_keys("diff_sizing", "dreamplace") == ("dreamplace", "sta")
    assert data_api.step_config_keys("macro_placement", "placeopt") == (
        "db",
        "placeopt",
        "macro_location",
    )
    assert data_api.step_config_keys("placement", "placeopt") == (
        "db",
        "placeopt",
        "optimization",
        "rcx",
        "sta",
        "routing",
    )
    assert data_api.step_config_keys("cts", "placeopt") == (
        "db",
        "cts",
        "optimization",
        "placeopt",
        "routing",
        "rcx",
        "sta",
    )
    assert data_api.step_config_keys("routing", "placeopt") == (
        "db",
        "routing",
        "optimization",
        "placeopt",
        "rcx",
        "sta",
    )
    assert data_api.step_config_keys("filler", "ecc") == (
        "db",
        StepEnum.FILLER.value,
    )
    assert data_api.step_config_keys("sta", "ecc") == (
        "db",
        StepEnum.RCX.value,
        StepEnum.STA.value,
    )
    assert data_api.step_config_keys("placement", "dreamplace") == ("dreamplace", "sta")
    assert data_api.step_config_keys("legalization", "dreamplace") == ("dreamplace",)
    assert data_api.step_config_keys("timing_optimization", "sizer") == (
        "db",
        "sizer",
        "sta",
        "routing",
        "dreamplace",
    )
    assert data_api.step_config_keys("preplace", "sizer") == ("db", "sizer", "routing")
    assert data_api.step_config_keys("synthesis", "yosys") == ("db",)
    assert data_api.step_config_keys("post_route_lec", "kepler_formal") == ()
    assert data_api.step_config_keys("placement", None) == ()


def test_step_config_keys_accept_exact_internal_step_names_only():
    cases = [
        (StepEnum.POST_FLOORPLAN.value, StepEnum.FLOORPLAN.value),
        (StepEnum.ROUTING.value, StepEnum.ROUTING.value),
        (StepEnum.RCX.value, StepEnum.RCX.value),
        ("sta", StepEnum.STA.value),
    ]

    for token, config_key in cases:
        keys = data_api.step_config_keys(token, "ecc")
        assert keys[0] == "db"
        assert config_key in keys

    for cli_token in (
        "Floorplan",
        "place",
        "route",
        "CTS",
        "RCX",
    ):
        assert data_api.step_config_keys(cli_token, "ecc") == ()

    assert data_api.step_config_keys("placement", "ECC") == ()
    assert data_api.step_config_keys("placement", "not-a-tool") == ()


def test_step_config_paths_return_expected_and_existing_paths(tmp_path):
    workspace_dir = tmp_path / "workspace"
    config_dir = workspace_dir / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "cts_ecc.json").write_text("{}")

    assert data_api.step_config_paths(workspace_dir, "cts", "ecc") == (
        config_dir / "db_ecc.json",
        config_dir / "cts_ecc.json",
    )
    assert data_api.step_config_paths(workspace_dir, "cts", "ecc", existing_only=True) == (
        config_dir / "cts_ecc.json",
    )
    assert data_api.step_config_paths(str(workspace_dir), "placement", "placeopt") == (
        config_dir / "db_ecc.json",
        config_dir / "placement.json",
        config_dir / "optimization.json",
        config_dir / "rcx_ecc.json",
        config_dir / "sta_ecc.json",
        config_dir / "routing_ecc.json",
    )
    assert data_api.step_config_paths(workspace_dir, "cts", "placeopt") == (
        config_dir / "db_ecc.json",
        config_dir / "cts_ecc.json",
        config_dir / "optimization.json",
        config_dir / "placement.json",
        config_dir / "routing_ecc.json",
        config_dir / "rcx_ecc.json",
        config_dir / "sta_ecc.json",
    )
    assert data_api.step_config_paths(workspace_dir, "routing", "placeopt") == (
        config_dir / "db_ecc.json",
        config_dir / "routing_ecc.json",
        config_dir / "optimization.json",
        config_dir / "placement.json",
        config_dir / "rcx_ecc.json",
        config_dir / "sta_ecc.json",
    )
    assert data_api.step_config_paths(workspace_dir, "cts", "placeopt", existing_only=True) == (
        config_dir / "cts_ecc.json",
    )
    assert data_api.step_config_paths(workspace_dir, "placement", "ECC") == ()


def test_workspace_config_metadata_is_private_and_step_enum_keyed():
    for public_name in (
        "WORKSPACE_CONFIG_FILENAMES",
        "STEP_CONFIG_KEYS",
        "WORKSPACE_STEP_BY_LOWER_NAME",
        "WORKSPACE_STEP_ALIASES",
    ):
        assert not hasattr(data_api, public_name)
        assert public_name not in data_api.__all__
        assert not hasattr(workspace_data, public_name)

    assert hasattr(workspace_data, "_WORKSPACE_CONFIG_FILENAMES")

    step_source = "".join(path.read_text() for path in Path("chipcompiler/data/step").glob("*.py"))
    assert "STEP_CONFIG" not in step_source
    assert "WORKSPACE_CONFIG" not in step_source


def test_workspace_data_does_not_import_cli_step_normalization():
    source = Path("chipcompiler/data/workspace/__init__.py").read_text()

    assert "chipcompiler.cli" not in source


def test_data_package_does_not_import_cli_modules():
    for source_path in Path("chipcompiler/data").rglob("*.py"):
        source = source_path.read_text()
        assert "from chipcompiler.cli" not in source, source_path
        assert "import chipcompiler.cli" not in source, source_path


def test_create_workspace_persists_pdk_root_in_parameters(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=str(pdk_root),
    )
    assert workspace is not None

    assert workspace is not None
    resolved_root = pdk_root.resolve()
    assert workspace.pdk.root == resolved_root
    assert workspace.parameters.data.get("pdk_root") == str(resolved_root)

    parameters_data = _read_parameters(workspace_dir / "home" / "params.toml")
    assert parameters_data.get("pdk_root") == str(resolved_root)


def test_load_workspace_restores_pdk_root_from_parameters(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=str(pdk_root),
    )

    loaded = load_workspace(str(workspace_dir))
    assert loaded is not None

    assert loaded is not None
    resolved_root = pdk_root.resolve()
    assert loaded.pdk.root == resolved_root
    assert loaded.parameters.data.get("pdk_root") == str(resolved_root)
    assert all(path.is_relative_to(resolved_root) for path in loaded.pdk.libs)


@pytest.mark.parametrize("compressed", [False, True])
def test_load_workspace_external_pdk_recovers_origin_sdc_spef(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters, compressed
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    tech = next((pdk_root / "prtech").rglob("*.lef"))
    lef = next(pdk_root.rglob("ICsprout55_9TSVT_basic.lef"))
    lib = next(pdk_root.rglob("*.lib"))
    sdc_source = tmp_path / "source.sdc"
    sdc_source.write_text(SDC_INPUT_TEMPLATE)
    import gzip

    spef_source = tmp_path / ("source.spef.gz" if compressed else "source.spef")
    spef_source.write_bytes(gzip.compress(b"# spef\n") if compressed else b"# spef\n")
    pdk_json = tmp_path / "pdk.json"
    pdk_json.write_text(
        json.dumps(
            {
                "name": "ics55",
                "root": str(pdk_root),
                "tech": str(tech),
                "lefs": [str(lef)],
                "libs": [str(lib)],
                "sdc": str(sdc_source),
                "spef": str(spef_source),
            }
        )
    )
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_json=str(pdk_json),
    )

    origin_sdc = (workspace_dir / "origin" / "source.sdc").resolve()
    origin_spef = (workspace_dir / "origin" / spef_source.name).resolve()
    assert origin_sdc.is_file()
    assert origin_spef.is_file()

    sdc_source.unlink()
    spef_source.unlink()

    loaded = load_workspace(str(workspace_dir))
    assert loaded is not None

    assert loaded is not None
    assert loaded.pdk.sdc == workspace_dir / "origin/pre_CTS/TYP_25_TYPICAL.tcl"
    assert origin_sdc.read_text() == SDC_INPUT_TEMPLATE
    assert loaded.pdk.spef == origin_spef


def test_prepare_workspace_for_rerun_deletes_old_artifacts_and_resets_runtime_state(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=str(pdk_root),
    )
    assert workspace is not None

    parameters_before = _read_parameters(workspace_dir / "home" / "params.toml")
    config_before = (workspace_dir / "config" / "filler_ecc.json").read_text()
    origin_before = (workspace_dir / "origin" / "gcd.v").read_text()

    step_dir = workspace_dir / "floorplan_ecc"
    (step_dir / "output").mkdir(parents=True)
    (step_dir / "data").mkdir()
    (step_dir / "feature").mkdir()
    (step_dir / "report").mkdir()
    (step_dir / "log").mkdir()
    (step_dir / "output" / "gcd_floorplan.png").write_text("old layout")
    (step_dir / "feature" / "floorplan.db.inst_dist.png").write_text("old metric")
    (step_dir / "log" / "floorplan.log").write_text("old log")
    flow_path = workspace_dir / "home" / "flow.json"
    json_write(
        flow_path,
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "floorplan",
                    "tool": "ecc",
                    "state": "Success",
                    "runtime": "0:03",
                    "peak memory (mb)": 99,
                    "info": {"kept": "yes"},
                    **step_fields("floorplan", "ecc"),
                }
            ],
        },
    )

    checklist_path = workspace_dir / "home" / "checklist.json"
    json_write(
        checklist_path,
        {
            "schema_version": 3,
            "kind": "signoff_checklist",
            "path": str(checklist_path),
            "checklist": [
                ChecklistItem(
                    id="pre_floorplan.check.die.area",
                    step="pre_floorplan",
                    category="area",
                    owner=CheckOwner.CHECKLIST,
                    policy=CheckPolicy.WARN,
                    state=CheckState.PASS,
                    title="check DIE area",
                ).to_record()
            ],
        },
    )

    class FakeEngineFlow:
        def __init__(self):
            self.workspace_steps = [
                type("Step", (), {"directory": str(step_dir)})(),
            ]
            self.engine_db = object()
            self.clear_calls = 0
            self.create_calls = 0

        def clear_states(self):
            self.clear_calls += 1
            data = json_read(flow_path)
            for step in data["steps"]:
                step["state"] = "Unstart"
                step["runtime"] = ""
                step["peak memory (mb)"] = 0
            json_write(flow_path, data)

        def create_step_workspaces(self):
            self.create_calls += 1
            (step_dir / "output").mkdir(parents=True)
            (step_dir / "log").mkdir()
            self.workspace_steps = [type("Step", (), {"directory": str(step_dir)})()]

    engine_flow = FakeEngineFlow()

    prepare_workspace_for_rerun(workspace, engine_flow)

    assert step_dir.exists()
    assert not (step_dir / "output" / "gcd_floorplan.png").exists()
    assert not (step_dir / "feature" / "floorplan.db.inst_dist.png").exists()
    assert not (step_dir / "log" / "floorplan.log").exists()
    assert (workspace_dir / "config" / "filler_ecc.json").read_text() == config_before
    assert (workspace_dir / "origin" / "gcd.v").read_text() == origin_before
    assert (workspace_dir / "log").exists()

    reset_parameters = _read_parameters(workspace_dir / "home" / "params.toml")
    parameters_before_json = parameters_before
    assert reset_parameters["pdk"] == parameters_before_json["pdk"]
    assert reset_parameters["design"] == parameters_before_json["design"]
    assert reset_parameters["top_module"] == parameters_before_json["top_module"]
    assert reset_parameters["clock"] == parameters_before_json["clock"]
    assert reset_parameters["frequency_max"] == parameters_before_json["frequency_max"]
    assert (
        reset_parameters["core"]["utilitization"] == parameters_before_json["core"]["utilitization"]
    )
    assert reset_parameters["core"]["margin"] == parameters_before_json["core"]["margin"]
    assert (
        reset_parameters["core"]["aspect_ratio"] == parameters_before_json["core"]["aspect_ratio"]
    )
    assert reset_parameters["die"]["size"] == []
    assert reset_parameters["die"]["area"] == 0
    assert reset_parameters["core"]["size"] == []
    assert reset_parameters["core"]["area"] == 0
    assert reset_parameters["core"]["bounding_box"] == ""

    reset_flow = json_read(flow_path)
    assert reset_flow["steps"][0]["state"] == "Unstart"
    assert reset_flow["steps"][0]["runtime"] == ""
    assert reset_flow["steps"][0]["peak memory (mb)"] == 0

    reset_checklist = json_read(checklist_path)
    assert reset_checklist["schema_version"] == 3
    assert reset_checklist["kind"] == "signoff_checklist"
    assert reset_checklist["checklist"] == []
    assert engine_flow.engine_db is None
    assert engine_flow.clear_calls == 1
    assert engine_flow.create_calls == 1

    parameter_path = workspace_dir / "home" / "params.toml"
    preserved_parameters = _read_parameters(parameter_path)
    preserved_parameters["die"] = {"size": [120.0, 80.0], "area": 9600.0}
    preserved_parameters["core"] = {
        **preserved_parameters["core"],
        "size": [100.0, 60.0],
        "area": 6000.0,
        "bounding_box": "0 0 100 60",
    }
    _write_parameters(parameter_path, preserved_parameters)
    workspace.parameters.data = preserved_parameters
    preserved_parameter_text = parameter_path.read_text()
    assert preserved_parameter_text

    workspace.parameters.path = None
    prepare_workspace_for_rerun(
        workspace,
        FakeEngineFlow(),
        preserve_user_inputs=True,
    )

    assert parameter_path.read_text() == preserved_parameter_text
    assert workspace.parameters.path == parameter_path
    assert (workspace_dir / "config" / "filler_ecc.json").read_text() == config_before


def test_create_workspace_sg13g2_persists_pdk_root_in_parameters(
    tmp_path, minimal_sg13g2_pdk_factory, default_sg13g2_parameters
):
    pdk_root = minimal_sg13g2_pdk_factory(tmp_path / "sg13g2")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="sg13g2",
        parameters=default_sg13g2_parameters,
        pdk_root=str(pdk_root),
    )
    assert workspace is not None

    assert workspace is not None
    resolved_root = pdk_root.resolve()
    assert workspace.pdk.root == resolved_root
    assert workspace.parameters.data.get("pdk_root") == str(resolved_root)

    parameters_data = _read_parameters(workspace_dir / "home" / "params.toml")
    assert parameters_data.get("pdk_root") == str(resolved_root)


def test_load_workspace_sg13g2_restores_pdk_root_from_parameters(
    tmp_path, minimal_sg13g2_pdk_factory, default_sg13g2_parameters
):
    pdk_root = minimal_sg13g2_pdk_factory(tmp_path / "sg13g2")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="sg13g2",
        parameters=default_sg13g2_parameters,
        pdk_root=str(pdk_root),
    )

    loaded = load_workspace(str(workspace_dir))
    assert loaded is not None

    assert loaded is not None
    resolved_root = pdk_root.resolve()
    assert loaded.pdk.root == resolved_root
    assert loaded.parameters.data.get("pdk_root") == str(resolved_root)
    assert all(path.is_relative_to(resolved_root) for path in loaded.pdk.libs)


def test_create_workspace_with_pdk_overrides_pdk_object_ignored(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    from chipcompiler.data.pdk import get_pdk

    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    pdk_obj = get_pdk("ics55", pdk_root=pdk_root)
    original_dont_use = pdk_obj.dont_use

    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk=pdk_obj,
        parameters=default_ics55_parameters,
        pdk_overrides={"dont_use": ["ICG*"]},
    )
    assert workspace is not None

    assert workspace is not None
    assert workspace.pdk.dont_use == original_dont_use


def test_create_workspace_pdk_overrides_typo_propagates(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    import pytest

    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    with pytest.raises(ValueError, match="unknown PDK override fields"):
        create_workspace(
            directory=str(workspace_dir),
            origin_def="",
            origin_verilog=str(rtl_path),
            pdk="ics55",
            parameters=default_ics55_parameters,
            pdk_root=str(pdk_root),
            pdk_overrides={"dontuse": ["ICG*"]},
        )
