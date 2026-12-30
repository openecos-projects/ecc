from unittest.mock import Mock, call

import pytest

from chipcompiler.data import PDK, EccData, EccOutput, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


@pytest.mark.parametrize("has_library", [True, False])
def test_run_filler_uses_mj_lifecycle_and_exports_gds(tmp_path, monkeypatch, has_library):
    class FakeFillerModule:
        def __init__(self):
            self.calls = []

        def init_mj(self, output_dir):
            self.calls.append(("init_mj", output_dir))

        def repair_antenna(self, *, step_json, report_path):
            self.calls.append(("repair_antenna", step_json.parent))
            step_json.write_text(
                '{"schema_version": 1, "step": "antenna_repair", "antenna_repair": '
                '{"violations_before": 0, "violations_after": 0, "diodes_inserted": 0}}'
            )
            return True

        def run_filler(self, config):
            self.calls.append(("run_filler", config))

        def destroy_mj(self):
            self.calls.append(("destroy_mj",))

        def gds_save(self, **kwargs):
            self.calls.append(("gds_save", kwargs))
            kwargs["output_path"].touch()
            return True

    filler_config = tmp_path / "config" / "filler_ecc.json"
    filler_data_dir = tmp_path / "filler_ecc" / "data" / "mj"
    library = tmp_path / "pdk.gds"
    library.touch()
    libraries = [library] if has_library else []
    mapping_file = tmp_path / "layer.map"
    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(gds=libraries, mapping_file=mapping_file),
        config={StepEnum.FILLER.value: filler_config},
    )
    workspace.parameters.data["geometry"] = {"clock_tree": False}
    gds = tmp_path / "filler.gds"
    step = EccStep(
        name=StepEnum.FILLER.value,
        directory=tmp_path / "filler_ecc",
        data=EccData(steps={StepEnum.FILLER.value: filler_data_dir}),
        output=EccOutput(gds=gds),
    )
    module = FakeFillerModule()

    def save_data(**_kwargs):
        module.calls.append(("save_data",))
        return True

    monkeypatch.setattr(ecc_runner, "EccSubFlow", Mock())
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    monkeypatch.setattr(ecc_runner, "save_data", save_data)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)
    warning = Mock()
    monkeypatch.setattr(workspace.logger, "warning", warning)

    assert ecc_runner.run_filler(workspace, step) is True
    assert module.calls == [
        ("init_mj", filler_data_dir),
        ("repair_antenna", filler_data_dir / "antenna_repairer"),
        ("run_filler", filler_config),
        ("destroy_mj",),
        (
            "gds_save",
            {
                "output_path": gds,
                "layer_map_path": mapping_file,
                "lib_gds_paths": libraries,
            },
        ),
        ("save_data",),
    ]
    if has_library:
        warning.assert_not_called()
    else:
        warning.assert_called_once_with(
            "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells", gds
        )


@pytest.mark.parametrize("failure", [None, "antenna", "clock_tree"])
def test_filler_captures_clock_tree_before_snapshot(tmp_path, monkeypatch, failure):
    from chipcompiler.tools.ecc.clock_tree import ClockTreeCaptureError
    from chipcompiler.tools.ecc.execution import physical

    workspace = Workspace(directory=tmp_path)
    workspace.parameters.data["geometry"] = {"clock_tree": True}
    step = EccStep(name=StepEnum.FILLER.value, data=EccData(steps={"filler": tmp_path}))
    module = Mock()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", Mock())
    monkeypatch.setattr(ecc_runner, "get_eda_instance", Mock(return_value=module))
    monkeypatch.setattr(physical, "repair_antennas", Mock(return_value=failure != "antenna"))
    monkeypatch.setattr(physical, "export_step_gds", Mock())
    operations = Mock()
    operations.attach_mock(module.clear_clock_tree, "clear")
    if failure == "clock_tree":
        operations.capture.side_effect = ClockTreeCaptureError("missing SPEF")
    monkeypatch.setattr(ecc_runner, "capture_filler_clock_tree", operations.capture)
    operations.save.return_value = True
    monkeypatch.setattr(ecc_runner, "save_data", operations.save)
    monkeypatch.setattr(ecc_runner, "run_analysis", Mock())

    assert ecc_runner.run_filler(workspace, step)
    assert workspace._runtime_publication_degraded is (failure is not None)
    assert operations.mock_calls == [
        call.capture(workspace, step, module),
        *([call.clear()] if failure == "clock_tree" else []),
        call.save(workspace=workspace, step=step, ecc_module=module),
    ]


def test_run_filler_stops_when_gds_export_fails(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, pdk=PDK(mapping_file=tmp_path / "layer.map"))
    step = EccStep(name=StepEnum.FILLER.value, output=EccOutput(gds=tmp_path / "filler.gds"))
    module = Mock()
    module.gds_save.side_effect = RuntimeError("native export failed")
    sub_flow = Mock()
    save = Mock()
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **_: sub_flow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_: module)
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)

    with pytest.raises(RuntimeError, match="native export failed"):
        ecc_runner.run_filler(workspace, step)
    sub_flow.update_step.assert_called_with(
        step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Imcomplete
    )
    save.assert_not_called()
    analysis.assert_not_called()


def test_eccdb_repair_and_filler_use_separate_scratch_directories(tmp_path):
    db = Mock()
    module = EccDbModule(db)
    with pytest.raises(ValueError, match="dedicated"):
        module.run_filler("config.json")
    db.run_mj.assert_not_called()
    module.init_mj(tmp_path)
    repair_dir = tmp_path / "antenna_repairer"
    receipt = repair_dir / "antenna_repair.step.json"
    report = repair_dir / "antenna_repair.rpt"
    module.repair_antenna(step_json=receipt, report_path=report)
    module.run_filler("config.json")
    assert db.run_mj.call_args_list == [
        call(
            "",
            {
                "operation": "repair_antenna",
                "temp_directory_path": str(repair_dir / "work"),
                "step_json": str(receipt),
                "report_path": str(report),
            },
        ),
        call(
            "config.json", {"operation": "filler", "temp_directory_path": str(tmp_path / "filler")}
        ),
    ]


@pytest.mark.parametrize("directory", [None, "", ".", "..", "/"])
def test_mj_rejects_unsafe_scratch_before_entering_native_code(tmp_path, directory):
    db = Mock()
    module = EccDbModule(db)
    module.init_mj(directory)
    with pytest.raises(ValueError, match="dedicated"):
        module.check_antenna()
    module.init_mj(tmp_path)
    with pytest.raises(ValueError, match="dedicated"):
        module.run_mj("antenna", temp_directory_path=directory)
    db.run_mj.assert_not_called()
