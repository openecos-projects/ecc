"""Tests for forwarding PDK GDS libraries and layer maps into iEMIR."""

from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.module import ECCToolsModule
from test.tools.ecc.test_emir import emir_case, write_native_emir_reports

__all__ = ["emir_case"]


def test_emir_dispatch_forwards_pdk_gds_and_layer_map(emir_case, tmp_path):
    workspace, step, module, _ = emir_case
    io_gds = tmp_path / "io.gds"
    io_gds.write_bytes(b"gds")
    layer_map = tmp_path / "ics55.layermap"
    layer_map.write_text("MET4 drawing 84 1\n")
    workspace.pdk.gds = [io_gds]
    workspace.pdk.mapping_file = layer_map
    write_native_emir_reports(step, "ir.rpt")

    assert runner.run_step(workspace, step, module) is True

    init_kwargs = module.init_emir.call_args.kwargs
    assert init_kwargs["gds_files"] == [io_gds]
    assert init_kwargs["gds_layer_map"] == layer_map


def test_emir_dispatch_omits_pdk_gds_with_warning_when_mapping_file_unset(emir_case, tmp_path):
    workspace, step, module, _ = emir_case
    std_gds = tmp_path / "stdcell.gds"
    std_gds.write_bytes(b"gds")
    workspace.pdk.gds = [std_gds]
    workspace.pdk.mapping_file = None
    workspace.logger = Mock()
    write_native_emir_reports(step, "ir.rpt")

    assert runner.run_step(workspace, step, module) is True

    init_kwargs = module.init_emir.call_args.kwargs
    assert init_kwargs["gds_files"] == []
    assert init_kwargs["gds_layer_map"] is None
    assert any(
        "pdk.mapping_file is unset" in str(call.args[0])
        for call in workspace.logger.warning.call_args_list
    )


def test_ecc_module_init_emir_forwards_gds_and_layer_map(tmp_path):
    fake_ecc = Mock()
    fake_ecc.init_emir.return_value = True
    wrapper = ECCToolsModule.__new__(ECCToolsModule)
    wrapper.ecc = fake_ecc
    io_gds = tmp_path / "io.gds"
    layer_map = tmp_path / "ics55.layermap"

    assert (
        wrapper.init_emir(
            output_dir=tmp_path / "out",
            power=tmp_path / "power.tsv",
            technology_file_path=tmp_path / "tech.tech",
            ploc_file_path=tmp_path / "power.ploc",
            supply_ground_nets={"VDD": "VSS", "VDDIO": "VSSIO"},
            gds_files=(io_gds,),
            gds_layer_map=layer_map,
            allow_unmapped_pg_pins=False,
        )
        is True
    )
    fake_ecc.init_emir.assert_called_once_with(
        tmp_path / "power.tsv",
        temp_directory_path=tmp_path / "out",
        technology_file_path=tmp_path / "tech.tech",
        ploc_files=[tmp_path / "power.ploc"],
        gds_files=[io_gds],
        gds_layer_map=layer_map,
        supply_ground_nets={"VDD": "VSS", "VDDIO": "VSSIO"},
        allow_unmapped_pg_pins=False,
    )


def test_ecc_module_init_emir_native_binding_accepts_gds_kwargs(tmp_path):
    try:
        real_module = ECCToolsModule()
    except ImportError:
        pytest.skip("ecc_py native extension is not installed")
    io_gds = tmp_path / "io.gds"
    layer_map = tmp_path / "ics55.layermap"
    with pytest.raises(ValueError, match="cannot read power input file"):
        real_module.init_emir(
            output_dir=tmp_path / "native_out",
            power=tmp_path / "missing_power.tsv",
            technology_file_path=tmp_path / "missing.tech",
            ploc_file_path=tmp_path / "missing.ploc",
            supply_ground_nets={"VDD": "VSS"},
            gds_files=[io_gds],
            gds_layer_map=layer_map,
            allow_unmapped_pg_pins=False,
        )
