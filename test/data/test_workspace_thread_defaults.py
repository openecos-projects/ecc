import json
import os
from pathlib import Path

import pytest

import chipcompiler
from chipcompiler.data import PDK, create_workspace
from chipcompiler.data.parameter import get_design_parameters
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.utility import json_read


def test_tool_config_stays_deterministic_under_host_affinity_and_env_budget(monkeypatch):
    configs_dir = Path(chipcompiler.__file__).resolve().parent / "tools/ecc/configs"
    pdk = PDK(name="ics55", version="v2")
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1})
    monkeypatch.setenv("ECC_THREADS", "2")

    assert tool_config(configs_dir, "floorplan_ecc.json", pdk)["ifp"]["thread_number"] == 16
    assert tool_config(configs_dir, "routing_ecc.json", pdk)["RT"]["-thread_number"] == "50"
    assert tool_config(configs_dir, "rcx_ecc.json", pdk)["thread_num"] == 64


@pytest.mark.parametrize(
    ("affinity", "env_threads", "explicit", "expected"),
    [
        ({0, 1}, None, False, (2, "2", 2)),
        (set(range(64)), "3", False, (3, "3", 3)),
        (set(range(64)), None, False, (16, "50", 64)),
        ({0, 1}, "2", True, (16, "050", 64)),
    ],
)
def test_workspace_materializes_thread_budget_and_preserves_overrides(
    tmp_path, minimal_ics55_pdk_factory, monkeypatch, affinity, env_threads, explicit, expected
):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: affinity)
    if env_threads is None:
        monkeypatch.delenv("ECC_THREADS", raising=False)
    else:
        monkeypatch.setenv("ECC_THREADS", env_threads)
    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    parameters = get_design_parameters("ics55", "gcd").data
    if explicit:
        parameters["config_overrides"] = {
            "floorplan": {"ifp": {"thread_number": 16}},
            "routing": {"RT": {"-thread_number": "050"}},
            "rcx": {"thread_num": 64},
        }
    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=parameters,
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "test-pdk")),
    )

    assert workspace is not None
    assert (
        json_read(workspace.config["floorplan"])["ifp"]["thread_number"],
        json_read(workspace.config["routing"])["RT"]["-thread_number"],
        json_read(workspace.config["rcx"])["thread_num"],
    ) == expected


def test_workspace_thread_budget_preserves_pdk_override(
    tmp_path, minimal_ics55_pdk_factory, monkeypatch
):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1})
    monkeypatch.setenv("ECC_THREADS", "2")
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "test-pdk")
    override = pdk_root / "ecc-configs/ecc/rcx_ecc.json"
    override.parent.mkdir(parents=True)
    override.write_text(json.dumps({"thread_num": 12}), encoding="utf-8")
    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=get_design_parameters("ics55", "gcd").data,
        pdk_root=str(pdk_root),
    )

    assert workspace is not None
    assert json_read(workspace.config["rcx"])["thread_num"] == 12
    assert json_read(workspace.config["floorplan"])["ifp"]["thread_number"] == 2
