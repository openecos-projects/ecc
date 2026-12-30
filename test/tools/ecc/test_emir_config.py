from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import (
    StepEnum,
    create_workspace,
)
from chipcompiler.data.workspace import refresh_workspace_config
from chipcompiler.tools.ecc import builder
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility import json_read, json_write


def test_emir_technology_stays_unset(tmp_path, minimal_ics55_pdk_factory):
    fixtures = Path(__file__).resolve().parents[2] / "fixtures"
    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=fixtures / "gcd/gcd.v",
        pdk="ics55",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
        parameters={},
    )

    assert workspace is not None
    config_path = workspace.config[StepEnum.EMIR.value]
    assert json_read(config_path)["technology_file_path"] == ""
    refresh_workspace_config(workspace)
    assert json_read(config_path)["technology_file_path"] == ""


@pytest.mark.parametrize("external_ploc", [False, True])
def test_emir_input_overrides_survive_workspace_refresh(
    tmp_path, minimal_ics55_pdk_factory, external_ploc
):
    fixtures = Path(__file__).resolve().parents[2] / "fixtures"
    technology_path = fixtures / "emir/ics55_synthetic.tech"
    template = Path(builder.__file__).parent / "configs" / "defaults" / "emir_ecc.json"
    override = json_read(template) | {
        "technology_file_path": str(technology_path),
        "ploc_file_path": str(tmp_path / "imported grid" / "power.ploc") if external_ploc else "",
        "supply_ground_nets": {"VDD": "VSS", "VDDIO": "VSSIO"},
        "allow_unmapped_pg_pins": True,
    }
    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=fixtures / "gcd/gcd.v",
        pdk="ics55",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
        parameters={"config_overrides": {"emir": override}},
    )
    assert workspace is not None
    config_path = workspace.config[StepEnum.EMIR.value]
    assert json_read(config_path) == override

    assert json_write(
        config_path,
        {"technology_file_path": "stale-path.tech", "ploc_file_path": "stale-grid.ploc"},
    )
    refresh_workspace_config(workspace)

    assert json_read(config_path) == override


@pytest.mark.parametrize("supply_returns", [{}, {"VDD": "VSS", "VDDIO": "VSSIO"}])
@pytest.mark.parametrize("allow_unmapped_pg_pins", [False, True])
def test_emir_wrapper_forwards_paths_and_uses_ifp_supply_file(
    tmp_path, supply_returns, allow_unmapped_pg_pins
):
    from chipcompiler.tools.ecc.eccdb_module import thread_budget

    database = Mock()
    module = EccDbModule(database)
    assert module.init_emir(
        tmp_path / "emir",
        tmp_path / "power.tsv",
        tmp_path / "process.tech",
        tmp_path / "power.ploc",
        supply_ground_nets=supply_returns,
        allow_unmapped_pg_pins=allow_unmapped_pg_pins,
    )
    assert module.run_emir()
    assert module.destroy_emir()
    database.run_emir.assert_called_once_with(
        options={
            "power": str(tmp_path / "power.tsv"),
            "temp_directory_path": str(tmp_path / "emir"),
            "technology_file_path": str(tmp_path / "process.tech"),
            "ploc_files": [str(tmp_path / "power.ploc")],
            "supply_ground_nets": supply_returns,
            "allow_unmapped_pg_pins": allow_unmapped_pg_pins,
            "thread_number": thread_budget(default=128),
        }
    )
