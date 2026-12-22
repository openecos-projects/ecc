"""Shared fixtures for ECC runner tests."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, Parameters, Workspace, create_workspace
from chipcompiler.data.parameter import get_design_parameters
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import ECCToolsModule
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.utility import json_write
from test.tools.ecc.sta_requests import sta_config


@pytest.fixture(params=["v1", "v2"])
def ics55_signoff(request):
    typ_min = [
        ("TYP", 25, "TYPICAL"),
        ("MIN", -40, "Cworst"),
        ("MIN", -40, "RCworst"),
        ("MIN", -40, "Cbest"),
        ("MIN", -40, "RCbest"),
    ]
    if request.param == "v1":
        return "v1", typ_min
    return "v2", [
        ("MAX", 125, "Cworst"),
        ("MAX", 125, "RCworst"),
        ("WCL", -40, "Cworst"),
        ("WCL", -40, "RCworst"),
        *typ_min,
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
def native_geometry(monkeypatch):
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
    module = Mock(spec=ECCToolsModule)
    module.feature_sammry.side_effect = lambda json_path: json_write(
        json_path, {"Design Layout": layout}
    )

    def save_geometry(output_dir, **_kwargs):
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "geometry.manifest").write_text("schema=ecc.geometry.v1\n")
        return True

    module.geometry_snapshot_save.side_effect = save_geometry
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    return module, layout
