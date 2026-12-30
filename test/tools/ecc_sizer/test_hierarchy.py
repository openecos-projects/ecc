"""A Sizer timing handoff must preserve physical names for custom constraints."""

from unittest.mock import Mock

import pytest

from chipcompiler.data import SkippableStepEnum
from chipcompiler.tools.ecc_sizer import builder, runner

from ._sizer_helpers import _workspace


@pytest.mark.parametrize(
    ("scenario", "bundle", "collision"),
    [
        ("custom", True, True),
        ("legacy", True, True),
        ("custom", True, False),
        ("builtin", True, True),
        ("builtin", True, False),
        ("custom", False, True),
    ],
)
def test_timing_dp_hierarchy_separates_only_conflicting_outputs(
    tmp_path, monkeypatch, scenario, bundle, collision
):
    workspace = _workspace(tmp_path)
    if scenario == "custom":
        workspace.parameters.data["sdc"]["timing_exception_txt"] = (
            "set_false_path -through [get_nets OUT]"
        )
    if scenario == "legacy":
        legacy = tmp_path / "legacy.sdc"
        legacy.write_text("set_dont_touch [get_nets OUT]\n")
        workspace.pdk.sdc = legacy

    snapshot = tmp_path / "design.edb" if bundle else None
    step = builder.build_step(
        workspace,
        SkippableStepEnum.TIMING_OPT.value,
        tmp_path / "in.def",
        tmp_path / "in.v",
        snapshot,
    )
    staged = builder.sizer_staging_verilog(step)
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"original")
    physical = builder.sizer_staging_def(step)
    physical.write_bytes(b"physical")
    module = Mock()
    module.eccdb_database.netlist.rename_detached_output_nets.return_value = (
        {"OUT": "OUT_internal"} if collision else {}
    )
    module.verilog_save.side_effect = lambda path: path.write_bytes(b"hierarchy")
    load = Mock(return_value=module)
    monkeypatch.setattr(runner.ecc_runner, "create_db_engine", load)
    result = runner._timing_dp_verilog(workspace, step)
    assert staged.read_bytes() == b"original"
    assert physical.read_bytes() == b"physical"
    assert step.input.db == snapshot
    if not bundle:
        load.assert_not_called()
        assert result == staged
        return
    module.eccdb_database.netlist.rename_detached_output_nets.assert_called_once_with()
    private = load.call_args.args[1]
    assert private.input.def_ == physical
    assert private.input.db is None
    assert private.input.verilog is None
    module.close.assert_called_once_with()
    module.def_save.assert_not_called()
    if collision and scenario != "builtin":
        assert result is None
        module.verilog_save.assert_not_called()
    elif collision:
        assert result is not None
        assert result.read_bytes() == b"hierarchy"
        assert result != staged
    else:
        module.verilog_save.assert_not_called()
        assert result == staged


def test_missing_hierarchy_export_cannot_reuse_old_file(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    step = builder.build_step(
        workspace,
        SkippableStepEnum.TIMING_OPT.value,
        tmp_path / "in.def",
        tmp_path / "in.v",
        tmp_path / "design.edb",
    )
    stale = builder.sizer_staging_verilog(step).with_name("sizer_timing.v.gz")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    module = Mock()
    module.eccdb_database.netlist.rename_detached_output_nets.return_value = {"OUT": "OUT_internal"}
    module.verilog_save.return_value = True
    monkeypatch.setattr(runner.ecc_runner, "create_db_engine", lambda *_: module)

    with pytest.raises(RuntimeError, match="Cannot export Sizer timing hierarchy"):
        runner._timing_dp_verilog(workspace, step)

    assert not stale.exists()
    module.close.assert_called_once_with()
