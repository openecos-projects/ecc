"""Optional snapshots leave physical results intact, including in worker-built steps."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.data.parameter import Parameters
from chipcompiler.engine import EngineFlow
from chipcompiler.replay.capture import capture_step
from chipcompiler.tools import eda
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.defview import run_defview
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility import json_write
from test.binary_v3 import bundle_directory


@pytest.fixture
def native_snapshot(thumbnail_renderer):
    module = Mock(spec=EccDbModule)
    module.def_save.side_effect = lambda def_path: Path(def_path).write_text("DEF\n")
    module.verilog_save.side_effect = lambda output_verilog: Path(output_verilog).write_text(
        "module gcd(); endmodule\n"
    )
    module.feature_sammry.side_effect = lambda json_path: json_write(json_path, {})

    module.save_data.side_effect = lambda path, **_: path.write_bytes(bundle_directory())
    module.ecc.replay_geometry = module.replay_geometry
    module.thumbnail = thumbnail_renderer()
    return module


@pytest.mark.parametrize("enabled", [None, True, False], ids=["existing-workspace", "on", "off"])
def test_snapshot_policy_preserves_physical_results(tmp_path, native_snapshot, enabled):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={} if enabled is None else {"geometry": {"snapshot": enabled}}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    assert runner.save_data(workspace, step, native_snapshot)
    capture = enabled is not False
    assert step.output.db is not None and Path(step.output.db).is_file()
    assert (step.output.image is not None) == capture
    assert native_snapshot.thumbnail.called == capture
    native_snapshot.def_save.assert_called_once_with(def_path=step.output.def_)
    native_snapshot.verilog_save.assert_called_once_with(output_verilog=step.output.verilog)
    native_snapshot.feature_step.assert_called_once_with(
        step=step.name, json_path=step.feature.step
    )
    native_snapshot.report_summary.assert_called_once_with(path=step.report.db)
    for path in (step.output.gds, step.feature.step, step.report.step):
        assert path is not None
        path.write_text("result\n")
    assert EngineFlow(workspace).check_step_result(step)


def test_explicit_defview_still_exports_geometry(tmp_path, native_snapshot, monkeypatch):
    monkeypatch.setenv("ECC_GEOMETRY_MODE", "headless")
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": False}}),
    )
    step = build_step(workspace, StepEnum.DEFVIEW.value, None, None)
    build_step_space(step)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.defview.get_eda_instance", lambda **_: native_snapshot
    )
    assert run_defview(workspace, step)
    assert step.output.db is not None and Path(step.output.db).is_file()
    assert step.output.image is not None and step.output.image.is_file()
    assert EngineFlow(workspace).check_step_result(step)


def test_disabled_layout_image_does_not_load_renderer(tmp_path, monkeypatch):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": False}}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    load_tool = Mock()
    monkeypatch.setattr(eda, "load_tool", load_tool)
    assert eda.save_layout_image(workspace, step)
    load_tool.assert_not_called()


def test_layout_image_without_gds_does_not_degrade_non_gds_steps(tmp_path, monkeypatch):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": True}}),
    )
    step = build_step(workspace, StepEnum.PREPLACE.value, None, None)
    load_tool = Mock()
    monkeypatch.setattr(eda, "load_tool", load_tool)
    assert eda.save_layout_image(workspace, step) is True
    load_tool.assert_not_called()


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_routing_replay_is_independent_of_automatic_snapshot(
    tmp_path, native_snapshot, record, snapshot
):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(
            data={"geometry": {"snapshot": snapshot}, "replay": {"enabled": record}}
        ),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    native_snapshot.replay_geometry.return_value = json.dumps(
        {"inst:u": {"kind": "instance", "bbox": [0, 0, 1, 1]}}
    )
    with capture_step(workspace, step) as outcome:
        outcome["ok"] = runner.save_data(workspace, step, native_snapshot)
    assert outcome["ok"]
    native_snapshot.save_data.assert_called_once()
    assert native_snapshot.thumbnail.called is snapshot
    assert native_snapshot.replay_geometry.called is record
    assert step.output.dir is not None
    root = step.output.dir / "geometry/replay"
    assert root.exists() is record
    if record:
        pointer = json.loads((root / "manifest.json").read_text())
        assert pointer["status"] == "complete"
        manifest = json.loads((root / pointer["manifest"]).read_text())
        assert manifest["frames"]
        assert step.output.db is not None and Path(step.output.db).is_file()


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip-display"])
def test_display_policy_keeps_geometry_and_feature_extraction(tmp_path, native_snapshot, skip):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={"skip_display_plots": skip}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    assert runner.save_data(workspace, step, native_snapshot)
    assert step.output.db and Path(step.output.db).is_file()
    assert native_snapshot.thumbnail.called is not skip
    native_snapshot.feature_step.assert_called_once_with(
        step=step.name, json_path=step.feature.step
    )
    native_snapshot.report_summary.assert_called_once_with(path=step.report.db)


def test_harden_layout_omits_thumbnail_only(tmp_path, native_snapshot):
    from chipcompiler.tools.ecc.harden_layout import save_harden_layout

    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={"skip_display_plots": True}),
    )
    step = build_step(workspace, StepEnum.HARDEN.value, None, None)
    build_step_space(step)
    if step.output.image is not None:
        step.output.image.write_text("stale thumbnail")
    save_harden_layout(workspace, step, native_snapshot)
    native_snapshot.thumbnail.assert_not_called()
    assert step.output.db and Path(step.output.db).is_file()
    assert step.output.image is None or not step.output.image.exists()
