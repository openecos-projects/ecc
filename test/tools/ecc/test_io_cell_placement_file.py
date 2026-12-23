"""IO cell file placement: registered options, a pre-run check, and native config."""

from pathlib import Path

import pytest

from chipcompiler.data import StepEnum
from chipcompiler.data.parameter import load_parameter, save_parameter
from chipcompiler.data.workspace import refresh_workspace_config
from chipcompiler.params import lookup_schema, update_workspace_param_value
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.builder import build_step, build_step_config, build_step_space
from chipcompiler.tools.ecc.io_cell_placement import io_cell_placement_file
from chipcompiler.utility import json_read


def _floorplan(io_placer_mode: str, **io_cell: object) -> dict[str, object]:
    return {"io_placer": {"mode": io_placer_mode, "io_cell": io_cell}}


def test_auto_mode_reads_no_file(tmp_path):
    assert io_cell_placement_file(_floorplan("io_cell", mode="auto"), tmp_path) is None
    assert io_cell_placement_file(_floorplan("auto"), tmp_path) is None
    assert io_cell_placement_file({"io_placer": {"mode": "auto"}}, tmp_path) is None


def test_file_mode_resolves_paths_like_ifp(tmp_path):
    ring = tmp_path / "io_ring.txt"
    ring.write_text("u_pad bottom 120.0\n")

    absolute = _floorplan("io_cell", mode="file", file_path=str(ring))
    relative = _floorplan("io_cell", mode="file", file_path="io_ring.txt")

    assert io_cell_placement_file(absolute, Path("/elsewhere")) == ring
    assert io_cell_placement_file(relative, tmp_path) == ring


@pytest.mark.parametrize(
    ("floorplan", "message"),
    [
        (_floorplan("auto", mode="file", file_path="ring.txt"), "io_placer.mode = io_cell"),
        (_floorplan("io_cell", mode="file", file_path=""), "needs floorplan.io_placer.io_cell"),
        (_floorplan("io_cell", mode="file"), "needs floorplan.io_placer.io_cell"),
        (_floorplan("io_cell", mode="file", file_path="missing.txt"), "file not found"),
        (_floorplan("io_cell", mode="fixed"), "must be auto or file"),
    ],
    ids=["io-pin-placer", "empty-path", "no-path", "missing-file", "unknown-mode"],
)
def test_file_mode_fails_when_ifp_could_not_use_the_file(tmp_path, floorplan, message):
    with pytest.raises(ValueError, match=message):
        io_cell_placement_file(floorplan, tmp_path)


def test_file_mode_options_are_registered():
    mode = lookup_schema("floorplan.io_placer.io_cell.mode")
    file_path = lookup_schema("floorplan.io_placer.io_cell.file_path")

    assert mode is not None and mode.default == "auto" and mode.choices == ("auto", "file")
    assert file_path is not None and file_path.default == ""


def _set_params(workspace, values: dict[str, object]) -> None:
    for key, value in values.items():
        schema = lookup_schema(key)
        assert schema is not None
        update_workspace_param_value(workspace, schema, value)
    assert save_parameter(workspace.parameters)
    workspace.parameters = load_parameter(workspace.parameters.path)
    refresh_workspace_config(workspace)


def _floorplan_step(workspace, name):
    step = build_step(workspace, name.value, None, None)
    build_step_space(step)
    build_step_config(workspace, step)
    return step


@pytest.mark.parametrize("name", [StepEnum.PRE_FLOORPLAN, StepEnum.MACRO_PLACEMENT])
def test_file_mode_reaches_the_native_floorplan_config(floorplan_workspace, native_geometry, name):
    module, _layout = native_geometry
    workspace = floorplan_workspace
    ring = workspace.config[StepEnum.FLOORPLAN.value].parent / "io ring.txt"
    ring.write_text("u_pad bottom 120.0\n")
    _set_params(
        workspace,
        {
            "floorplan.io_placer.mode": "io_cell",
            "floorplan.io_placer.io_cell.mode": "file",
            "floorplan.io_placer.io_cell.file_path": (
                ring.name if name == StepEnum.MACRO_PLACEMENT else str(ring)
            ),
        },
    )

    step = _floorplan_step(workspace, name)
    assert ecc_runner.run_step(workspace, step)

    io_cell = json_read(module.init_fp.call_args.kwargs["config"])["io_placer"]["io_cell"]
    assert (io_cell["mode"], io_cell["file_path"]) == ("file", str(ring))


@pytest.mark.parametrize(
    "name", [StepEnum.PRE_FLOORPLAN, StepEnum.MACRO_PLACEMENT, StepEnum.POST_FLOORPLAN]
)
def test_a_missing_placement_file_stops_before_ifp(floorplan_workspace, native_geometry, name):
    module, _layout = native_geometry
    workspace = floorplan_workspace
    _set_params(
        workspace,
        {
            "floorplan.io_placer.mode": "io_cell",
            "floorplan.io_placer.io_cell.mode": "file",
            "floorplan.io_placer.io_cell.file_path": str(workspace.directory / "absent.txt"),
        },
    )

    step = _floorplan_step(workspace, name)
    with pytest.raises(ValueError, match="file not found"):
        ecc_runner.run_step(workspace, step)
    module.init_fp.assert_not_called()
