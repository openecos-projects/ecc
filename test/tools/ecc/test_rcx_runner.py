import gzip
import json
from typing import Any
from unittest.mock import Mock

from chipcompiler.data import (
    EccData,
    EccOutput,
    EccStep,
    OriginDesign,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.tools.ecc import rcx
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.checklist import EccRcxChecklist
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


class FakeRcxModule:
    def __init__(self, *, init_ok=True, run_ok=True):
        self.calls = []
        self.init_ok = init_ok
        self.run_ok = run_ok

    def update_step_paths(self, **kwargs):
        self.calls.append(("update_step_paths", kwargs))

    def init_rcx(self, **kwargs):
        self.calls.append(("init_rcx", kwargs))
        return self.init_ok

    def run_rcx(self):
        self.calls.append(("run_rcx",))
        return self.run_ok

    def destroy_rcx(self):
        self.calls.append(("destroy_rcx",))


def _make_rcx_step(tmp_path):
    return EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=tmp_path / "rcx_ecc" / "data"),
        output=EccOutput(dir=tmp_path / "rcx_ecc" / "output"),
    )


def test_run_rcx_propagates_init_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(init_ok=False)
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert [call for call in module.calls if call[0] == "init_rcx"] == [
        ("init_rcx", {"config": ""})
    ]
    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" not in call_names
    assert call_names.count("destroy_rcx") == 1
    sub_flow.update_step.assert_any_call(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
    )


def test_run_rcx_propagates_native_run_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(run_ok=False)
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" in call_names
    assert call_names.count("destroy_rcx") == 1
    sub_flow.update_step.assert_any_call(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
    )


def test_run_rcx_publishes_fresh_spef_and_releases_extractor_once(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    module: Any = FakeRcxModule()

    def run_native_extraction():
        module.calls.append(("run_rcx",))
        (spef_writer / "gcd_Cworst_125C.spef").write_text("*SPEF\n", encoding="utf-8")
        return True

    module.run_rcx = run_native_extraction
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(rcx, "save_rcx_spef_feature_facts", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_rcx(workspace, step, module) is True

    published = tmp_path / "rcx_ecc" / "output" / "gcd_Cworst_125C.spef"
    assert published.read_text(encoding="utf-8") == "*SPEF\n"
    assert step.output.spef == [published]
    call_names = [call[0] for call in module.calls]
    assert call_names.count("destroy_rcx") == 1
    sub_flow.update_step.assert_any_call(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Success
    )


def test_run_rcx_config_failure_stops_before_native_initialization(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    config = tmp_path / "rcx.json"
    config.write_text("{}", encoding="utf-8")
    workspace.config["rcx"] = config
    module: Any = FakeRcxModule()
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)
    monkeypatch.setattr("chipcompiler.utility.json_write", lambda *_: False)

    assert not ecc_runner.run_rcx(workspace, step, module)
    assert [call[0] for call in module.calls] == ["update_step_paths"]
    sub_flow.update_step.assert_called_with(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
    )


def test_run_rcx_requests_native_gzip_without_mutating_workspace_config(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    data = step.data.dir
    assert data is not None and step.output.dir is not None
    writer = data / "spef_writer"
    config = tmp_path / "rcx.json"
    original = {"output": "rcx_ecc/data", "corners": [{"process_file": "typ.tech"}]}
    config.write_text(json.dumps(original), encoding="utf-8")
    workspace.config["rcx"] = config
    step.output.spef = [data / "gcd_TYPICAL_25C.spef"]
    module: Any = FakeRcxModule()

    def extract():
        path = next(call[1]["config"] for call in module.calls if call[0] == "init_rcx")
        assert json.loads(path.read_text()) == {
            "output": str(data),
            "corners": [{"process_file": str(tmp_path / "typ.tech")}],
            "compress_spef": True,
        }
        writer.mkdir()
        (writer / "gcd_TYPICAL_25C.spef.gz").write_bytes(gzip.compress(b"*SPEF\n"))
        return True

    module.run_rcx = extract
    monkeypatch.setattr(rcx, "EccSubFlow", Mock())
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(rcx, "save_rcx_spef_feature_facts", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_rcx(workspace, step, module)
    assert json.loads(config.read_text()) == original
    assert step.output.spef == [step.output.dir / "gcd_TYPICAL_25C.spef.gz"]


def test_run_rcx_wipes_stale_spef_and_fails_when_extraction_produces_nothing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    stale_spef = spef_writer / "stale.spef"
    stale_spef.write_text("*SPEF\nstale\n", encoding="utf-8")
    module: Any = FakeRcxModule()
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert not stale_spef.exists()
    assert not (tmp_path / "rcx_ecc" / "output" / "stale.spef").exists()
    sub_flow.update_step.assert_any_call(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
    )


def test_run_rcx_fails_when_spef_writer_dir_is_missing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule()
    sub_flow = Mock()
    monkeypatch.setattr(rcx, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    sub_flow.update_step.assert_any_call(
        step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
    )


def test_rcx_checklist_strips_top_module_from_spef_corner(tmp_path):
    checklist = EccRcxChecklist.__new__(EccRcxChecklist)
    checklist.workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project_gcd_ws_0002", top_module="gcd"),
    )

    assert checklist.spef_corner_name("/rcx/gcd_Cworst_125C.spef") == "Cworst"


def test_rcx_checklist_uses_top_module_for_spef_design_token(tmp_path):
    spef = tmp_path / "gcd_Cworst_125C.spef"
    spef.write_text('*SPEF "IEEE 1481-1998"\n*DESIGN "gcd"\n*NAME_MAP\n')
    checklist = EccRcxChecklist.__new__(EccRcxChecklist)
    checklist.workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project_gcd_ws_0002", top_module="gcd"),
    )

    assert checklist.check_spef_file(str(spef)) is True
