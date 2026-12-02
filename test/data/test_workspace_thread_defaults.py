import pytest

from chipcompiler.data import create_workspace
from chipcompiler.data.parameter import get_design_parameters
from chipcompiler.utility import json_read
from chipcompiler.utility.threads import effective_default_threads


def test_effective_default_threads_caps_and_handles_unknown_cpu_count(monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: None)

    assert effective_default_threads(64) == 4
    assert effective_default_threads(64, cpu_count=2) == 2
    assert effective_default_threads(2, cpu_count=64) == 2
    assert effective_default_threads(0, cpu_count=2) == 1


@pytest.mark.parametrize("explicit", [False, True])
def test_workspace_materializes_thread_defaults_and_preserves_overrides(
    tmp_path, minimal_ics55_pdk_factory, monkeypatch, explicit
):
    monkeypatch.setattr("os.cpu_count", lambda: 2)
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
    ) == ((16, "050", 64) if explicit else (2, "2", 2))
