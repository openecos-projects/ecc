from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.data import (
    create_workspace,
    load_workspace,
)


def _read_parameters(path):
    """Read a workspace config (home/params.toml) as a flat parameter dict."""
    from chipcompiler.data.parameter import load_parameter

    return load_parameter(Path(path)).data


def _write_parameters(path, data):
    """Write a flat parameter dict back to a workspace config (home/params.toml)."""
    from chipcompiler.data.parameter import Parameters, save_parameter

    assert save_parameter(Parameters(path=Path(path), data=dict(data)))


def _create_loaded_ics55_workspace(
    tmp_path,
    workspace_name,
    minimal_ics55_pdk_factory,
    default_ics55_parameters,
) -> tuple[Path, Any]:
    pdk_root = minimal_ics55_pdk_factory(tmp_path / f"{workspace_name}_pdk")
    rtl_path = tmp_path / f"{workspace_name}.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / workspace_name
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=deepcopy(default_ics55_parameters),
        pdk_root=str(pdk_root),
    )

    return workspace_dir, load_workspace(str(workspace_dir))
