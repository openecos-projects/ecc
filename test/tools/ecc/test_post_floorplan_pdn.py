"""The post-floorplan mesh follows actual instantiation, not library inventory."""

import gzip
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data.config_params.floorplan import pdn_defaults
from chipcompiler.data.parameter import get_parameters
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.macro_location import record_ifp_macro_placement_provenance
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.refresh import init_workspace_config, refresh_workspace_config
from chipcompiler.engine.workspace.configuration import _should_apply_parameter
from chipcompiler.params import lookup_schema, update_workspace_param_value
from chipcompiler.tools.ecc.execution.floorplan import run_post_floorplan
from chipcompiler.utility import json_read

CORE = "MACRO INV CLASS CORE ; PIN Z PORT LAYER MET5 ; END END Z END INV\n"
BLOCK = "MACRO RAM CLASS BLOCK ; OBS LAYER MET5 ; END END RAM\n"
LOW = """MACRO ROM CLASS BLOCK ;
  # LAYER MET5 ;
  PROPERTY NOTE "LAYER MET5 ;" ;
  OBS LAYER MET4 ; END
END ROM
"""


def _def(*masters):
    rows = "\n".join(f"- u{i}\n  {master} + FIXED ( 0 0 ) N ;" for i, master in enumerate(masters))
    return f"COMPONENTS {len(masters)} ;\n{rows}\nEND COMPONENTS\nNETS 1 ;\n- n RAM ;\nEND NETS\n"


@pytest.fixture
def block(tmp_path):
    lef = tmp_path / "cells.lef"
    lef.write_text(CORE + BLOCK + LOW)
    pdk = PDK(name="ics55", version="v2", root=tmp_path / "pdk", lefs=[lef])
    ws = Workspace(directory=tmp_path, pdk=pdk, parameters=get_parameters("ics55"))
    init_workspace_config(ws)
    step = EccStep(name="post_floorplan")
    design = tmp_path / "placed.def"
    design.write_text(_def("RAM", "RAM"))
    step.input.def_ = design
    return ws, step


def _run(ws, step):
    ops = Mock()
    native = ops.get_eda_instance.return_value
    ops.save_data.return_value = True
    assert run_post_floorplan(ws, step, ops=ops)
    path = Path(native.init_fp.call_args.kwargs["config"])
    return path, json_read(path)["pdn_generator"]


def _mesh(pdn):
    return {key: pdn[key] for key in ("stripe", "connect_layers")}


@pytest.mark.parametrize("automatic", [True, False])
def test_instantiated_macros_extend_only_runtime_mesh(block, automatic):
    ws, step = block
    ws.config["macro_location"].write_text("placeInstance u0 1 2 R0\nplaceInstance u1 2 1 R0\n")
    if automatic:
        record_ifp_macro_placement_provenance(ws)
    else:
        ws.parameters.data["macro"] = {"placements": [{"instance": "u0"}, {"instance": "u1"}]}
    shared = ws.config["floorplan"]
    original = shared.read_bytes()
    expected = pdn_defaults(ws.pdk, "auto")
    assert _mesh(json_read(shared)["pdn_generator"]) == expected
    expected["stripe"].append(
        {
            "routing_layer_name": "T4M2",
            "width_micron": 6.0,
            "pitch_micron": 16.0,
            "offset_micron": 0.5,
        }
    )
    expected["connect_layers"].append(
        {
            "bottom_routing_layer_name": "MET5",
            "top_routing_layer_name": "T4M2",
        }
    )
    for _ in range(2):
        path, pdn = _run(ws, step)
        assert path.name == "floorplan_ecc_post.json"
        assert _mesh(pdn) == expected
        assert shared.read_bytes() == original


@pytest.mark.parametrize("master", ["RAM", "INV"])
def test_power_ring_survives_runtime_mesh_selection(block, master):
    ws, step = block
    ring = [
        {
            "layers": [
                {"routing_layer_name": name, "width_micron": 4, "spacing_micron": 2}
                for name in ("MET4", "MET5")
            ],
            "core_offset_micron": 3,
        }
    ]
    ws.parameters.data["config_overrides"] = {"floorplan": {"pdn_generator": {"ring": ring}}}
    refresh_workspace_config(ws)
    # The native loader prefers the compressed design over the stale plain DEF.
    step.input.def_.with_suffix(".def.gz").write_bytes(gzip.compress(_def(master).encode()))
    expected = json_read(ws.config["floorplan"])["pdn_generator"]
    assert expected["ring"] == ring
    _, pdn = _run(ws, step)
    if master == "RAM":
        chip = pdn_defaults(ws.pdk, "io_cell")
        expected["stripe"].extend(s for s in chip["stripe"] if s["routing_layer_name"] == "T4M2")
        expected["connect_layers"].extend(
            pair for pair in chip["connect_layers"] if pair["top_routing_layer_name"] == "T4M2"
        )
    assert pdn == expected


@pytest.mark.parametrize(
    ("library", "master", "tcl"),
    [(CORE, "INV", ""), (CORE + BLOCK, "INV", "# header\n"), (BLOCK + LOW, "ROM", "")],
)
def test_only_instantiated_met5_blocks_count(block, library, master, tcl):
    ws, step = block
    ws.pdk.lefs[0].write_text(library)
    ws.config["macro_location"].write_text(tcl)
    step.input.def_.write_text(_def(master))
    step.input.verilog = ws.directory / "stale.v"
    step.input.verilog.write_text("RAM stale();")
    _, pdn = _run(ws, step)
    assert _mesh(pdn) == pdn_defaults(ws.pdk, "auto")


@pytest.mark.parametrize("key", ["stripe", "connect_layers"])
@pytest.mark.parametrize("explicit", [True, False])
def test_ownership_of_either_list_preserves_both_across_refresh(block, key, explicit):
    ws, step = block
    shared = ws.config["floorplan"]
    config = json_read(shared)
    expected = _mesh(config["pdn_generator"])
    if explicit:
        schema = lookup_schema(f"floorplan.pdn_generator.{key}")
        assert schema is not None
        assert _should_apply_parameter(ws, schema, expected[key])
        update_workspace_param_value(ws, schema, expected[key])
        assert not _should_apply_parameter(ws, schema, expected[key])
    else:
        if key == "stripe":
            expected[key][0]["pitch_micron"] = 20
        else:
            expected[key].pop()
        shared.write_text(json.dumps(config))
    for _ in range(2):
        _, pdn = _run(ws, step)
        assert _mesh(pdn) == expected
        refresh_workspace_config(ws)
        assert _mesh(json_read(shared)["pdn_generator"]) == expected


@pytest.mark.parametrize("key", ["stripe", "connect_layers"])
def test_removing_explicit_custom_mesh_restores_automatic_policy(block, key):
    ws, step = block
    ws.parameters.data["config_overrides"] = {"floorplan": {"pdn_generator": {key: []}}}
    refresh_workspace_config(ws)
    assert _run(ws, step)[1][key] == []
    ws.parameters.data["config_overrides"] = {}
    refresh_workspace_config(ws)
    assert _mesh(json_read(ws.config["floorplan"])["pdn_generator"]) == pdn_defaults(ws.pdk, "auto")
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"


def test_pdk_carried_custom_met5_mesh_is_not_ecc_owned(block):
    ws, step = block
    patch = ws.directory / "pdk/ecc-configs/ecc/floorplan_ecc.json"
    patch.parent.mkdir(parents=True)
    config = json_read(ws.config["floorplan"])
    config["pdn_generator"]["stripe"][0]["pitch_micron"] = 20
    patch.write_text(json.dumps(config))
    ws.config["floorplan"].write_text(json.dumps(config))
    _, pdn = _run(ws, step)
    assert _mesh(pdn) == pdn_defaults(ws.pdk, "auto")


@pytest.mark.parametrize("mode", ["io_cell", "io_pads", "other_pdk"])
def test_chip_and_other_pdk_are_not_eligible(block, mode):
    ws, step = block
    shared = ws.config["floorplan"]
    config = json_read(shared)
    if mode == "io_cell":
        config["io_placer"]["mode"] = mode
    elif mode == "io_pads":
        config["pdn_generator"]["source_mode"] = mode
    else:
        ws.pdk = PDK(name="custom", lefs=ws.pdk.lefs)
    shared.write_text(json.dumps(config))
    _, pdn = _run(ws, step)
    assert pdn == config["pdn_generator"]


def test_effective_lef_precedence_and_compressed_pin_and_def(block):
    ws, step = block
    pin = ws.directory / "pin.lef.gz"
    pin.write_bytes(
        gzip.compress(b"MACRO MEM class block ; PIN A PORT layer MET5 ; END END A END MEM")
    )
    step.input.def_ = ws.directory / "input.def.gz"
    step.input.def_.write_bytes(gzip.compress(_def("MEM").encode()))
    ws.parameters.data["config_overrides"] = {"db": {"INPUT": {"lef_paths": [str(pin)]}}}
    assert _mesh(_run(ws, step)[1]) == pdn_defaults(ws.pdk, "auto")
    ws.config["db"].write_text("invalid")
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"
    ws.parameters.data["config_overrides"] = {}
    ws.pdk.lefs = [ws.directory / "missing.lef", pin]
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"


def test_step_verilog_precedes_origin_and_ignores_comments(block):
    ws, step = block
    ws.design.origin_def = step.input.def_
    step.input.def_ = None
    step.input.verilog = ws.directory / "top.v"
    step.input.verilog.write_text("// RAM stale();\n/* RAM fake(); */\nROM only();")
    assert _mesh(_run(ws, step)[1]) == pdn_defaults(ws.pdk, "auto")
    step.input.verilog.write_text("module top; RAM u_mem\n(.A(a)); endmodule")
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"
    ws.design.origin_verilog = step.input.verilog
    step.input.verilog = None
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"
    ws.design.origin_def = None
    assert _run(ws, step)[0].name == "floorplan_ecc_post.json"
