"""Sizer must read one consistent net namespace across both handoff files."""

from unittest.mock import Mock

import pytest

from chipcompiler.data import SkippableStepEnum, StepEnum
from chipcompiler.tools.ecc_sizer import builder, runner

from ._sizer_helpers import _workspace


@pytest.mark.parametrize(
    ("step_name", "constraint_source", "detached"),
    [
        (SkippableStepEnum.TIMING_OPT.value, "generated", True),
        (SkippableStepEnum.TIMING_OPT.value, "generated", False),
        (SkippableStepEnum.TIMING_OPT.value, "custom", True),
        (SkippableStepEnum.TIMING_OPT.value, "fragments", True),
        (StepEnum.PREPLACE.value, "generated", True),
    ],
)
def test_sizer_materializes_only_detached_outputs_for_generated_sdc(
    tmp_path, monkeypatch, step_name, constraint_source, detached
):
    workspace = _workspace(tmp_path)
    if constraint_source == "fragments":
        workspace.parameters.data["sdc"]["timing_exception_txt"] = (
            "set_false_path -through [get_nets OUT]"
        )
    elif constraint_source == "custom":
        workspace.pdk.sdc = tmp_path / "custom.sdc"
        assert workspace.pdk.sdc is not None
        workspace.pdk.sdc.write_text("set_dont_touch [get_nets OUT]\n")
    bundle = tmp_path / "design.edb"
    bundle.touch()
    definition = tmp_path / "design.def"
    definition.touch()
    verilog = tmp_path / "design.v"
    verilog.touch()
    step = builder.build_step(workspace, step_name, definition, verilog, bundle)
    builder.build_step_space(step)
    builder.build_step_config(workspace, step)
    command = step.script.sizer_cmd
    assert command is not None
    original = command.read_text()
    private = tmp_path / "staging"
    private.mkdir()
    module = Mock()
    rename = module.eccdb_database.netlist.rename_detached_output_nets
    rename.return_value = {"OUT": "OUT_internal"} if detached else {}
    monkeypatch.setattr(runner.ecc_runner, "create_db_engine", lambda *_: module)
    monkeypatch.setattr(runner, "prepare_timing_context", Mock())

    runner._prepare_sizer_inputs(workspace, step, private, command)
    assert (step.input.def_, step.input.verilog, step.input.db) == (definition, verilog, bundle)
    if constraint_source != "generated" or step_name == StepEnum.PREPLACE.value:
        rename.assert_not_called()
        assert command.read_text() == original
        return
    rename.assert_called_once_with()
    module.close.assert_called_once_with()
    if not detached:
        module.def_save.assert_not_called()
        module.verilog_save.assert_not_called()
        assert command.read_text() == original
        return
    module.def_save.assert_called_once_with(private / "input.def")
    module.verilog_save.assert_called_once_with(private / "input.v.gz")
    assert command.read_text() == original.replace(
        str(definition), str(private / "input.def")
    ).replace(str(verilog), str(private / "input.v.gz"))


def test_failed_sizer_input_export_closes_database_before_retry(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    bundle = tmp_path / "design.edb"
    bundle.touch()
    step = builder.build_step(
        workspace, SkippableStepEnum.TIMING_OPT.value, None, tmp_path / "design.v", bundle
    )
    command = tmp_path / "sizer.tcl"
    command.write_text("original")
    module = Mock()
    module.eccdb_database.netlist.rename_detached_output_nets.return_value = {"OUT": "OUT_internal"}
    module.verilog_save.side_effect = OSError("failed to export paired netlist")
    monkeypatch.setattr(runner.ecc_runner, "create_db_engine", lambda *_: module)
    monkeypatch.setattr(runner, "prepare_timing_context", Mock())

    with pytest.raises(OSError, match="failed to export paired netlist"):
        runner._prepare_sizer_inputs(workspace, step, tmp_path, command)

    module.close.assert_called_once_with()
    assert command.read_text() == "original"
