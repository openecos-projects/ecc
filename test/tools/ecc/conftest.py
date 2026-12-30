"""Shared fixtures for ECC runner tests."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, Parameters, Workspace, create_workspace
from chipcompiler.data.parameter import get_design_parameters
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility import json_write
from test.tools.ecc.sta_requests import sta_config


@pytest.fixture
def ics55_signoff():
    return [
        ("MAX", 125, "Cworst"),
        ("MAX", 125, "RCworst"),
        ("WCL", -40, "Cworst"),
        ("WCL", -40, "RCworst"),
        ("TYP", 25, "TYPICAL"),
        ("MIN", -40, "Cworst"),
        ("MIN", -40, "RCworst"),
        ("MIN", -40, "Cbest"),
        ("MIN", -40, "RCbest"),
        ("ML", 125, "Cworst"),
        ("ML", 125, "RCworst"),
        ("ML", 125, "Cbest"),
        ("ML", 125, "RCbest"),
    ]


@pytest.fixture
def timing_workspace(tmp_path):
    config = sta_config()
    for library in config["liberty"]:
        library["path"] = [str(tmp_path / Path(path).name) for path in library["path"]]
        for path in library["path"]:
            Path(path).touch()
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps(config))
    (tmp_path / "origin").mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(
            name="ics55", version="v2", libs=[Path(path) for path in config["liberty"][0]["path"]]
        ),
        config={"sta": config_path},
        parameters=Parameters(data={"clock": "clk", "frequency_max": 100}),
    )
    generate_timing_scripts(workspace)
    return workspace


@pytest.fixture
def floorplan_workspace(tmp_path, minimal_ics55_pdk_factory):
    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    parameters = get_design_parameters("ics55", "gcd").data
    parameters["run_analysis"] = False
    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=parameters,
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    assert workspace is not None
    return workspace


@pytest.fixture
def native_geometry(monkeypatch, thumbnail_renderer):
    thumbnail_renderer()
    # Site/row alignment makes this realized die non-square even when the
    # requested aspect ratio is 1. It must remain an output, not a new input.
    layout = {
        "die_bounding_width": 1487.2,
        "die_bounding_height": 1488.0,
        "die_area": 2212953.6,
        "core_bounding_width": 1483.2,
        "core_bounding_height": 1484.0,
        "core_area": 2201068.8,
    }
    module = Mock(spec=EccDbModule)
    module.feature_sammry.side_effect = lambda json_path: json_write(
        json_path, {"Design Layout": layout}
    )

    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    return module, layout


@pytest.fixture
def model_export(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc import harden
    from chipcompiler.tools.ecc.builder import build_step, build_step_space

    config = tmp_path / "config/sta_ecc.json"
    config.parent.mkdir()
    config.write_text("{}")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project", top_module="core"),
        pdk=PDK(mapping_file=tmp_path / "layers.map"),
    )
    step = build_step(workspace, "harden", input_def=None, input_verilog=None)
    build_step_space(step)
    items: list[dict] = [
        {
            "corner": "TYP",
            "temperature": 25,
            "rcx_corner": "TYPICAL",
            "liberty_files": [str(tmp_path / "tt.lib")],
            "spef_file": str(tmp_path / "tt.spef"),
        },
        {
            "corner": "MIN",
            "temperature": -40,
            "rcx_corner": "Cbest",
            "liberty_files": [str(tmp_path / "ff.lib")],
            "spef_file": str(tmp_path / "cbest.spef"),
        },
    ]
    # An attribute-list spec keeps the mock out of the native capability check.
    native = Mock(spec=dir(EccDbModule))
    native.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")

    for item in items:
        for path in [*item["liberty_files"], item["spef_file"]]:
            Path(path).touch()
        (tmp_path / f"{item['corner']}_{item['rcx_corner']}.tcl").touch()

    def write_model(**kwargs):
        for key in ("output_lib_path", "output_min_lib_path"):
            path = kwargs[key]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"libraries": kwargs["lib_paths"], "spef": kwargs["spef_path"], "mode": key}
                )
            )

    native.write_timing_model.side_effect = write_model
    monkeypatch.setattr(ecc_runner, "EccSubFlow", Mock())
    monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda *_: items)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_: native)
    monkeypatch.setattr(ecc_runner, "run_analysis", Mock())
    monkeypatch.setattr(
        harden, "step_tcl_path", lambda _ws, _step, *, corner, rc: tmp_path / f"{corner}_{rc}.tcl"
    )
    return workspace, step, items, native
