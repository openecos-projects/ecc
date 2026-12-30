"""STA and RC extraction through the ECC runner."""

import gzip
import json
import shutil
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.data import (
    EccData,
    EccOutput,
    EccStep,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc import spef_io
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.fakes import _fake_logger, _fake_subflow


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
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(init_ok=False)
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert [call for call in module.calls if call[0] == "init_rcx"] == [
        ("init_rcx", {"config": ""})
    ]
    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" not in call_names
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_propagates_native_run_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(run_ok=False)
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" in call_names
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_publishes_fresh_spef_and_releases_extractor_once(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    module: Any = FakeRcxModule()

    def run_native_extraction():
        module.calls.append(("run_rcx",))
        (spef_writer / "gcd_Cworst_125C.spef").write_text("*SPEF\n", encoding="utf-8")
        return True

    module.run_rcx = run_native_extraction
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "save_rcx_spef_feature_facts", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_rcx(workspace, step, module) is True

    published = tmp_path / "rcx_ecc" / "output" / "gcd_Cworst_125C.spef"
    assert published.read_text(encoding="utf-8") == "*SPEF\n"
    assert step.output.spef == [published]
    call_names = [call[0] for call in module.calls]
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Success,
    } in sub_flow.updates


@pytest.mark.parametrize("failure", ["extraction", "publication"])
def test_rcx_rerun_keeps_published_set_after_native_data_wipe(tmp_path, monkeypatch, failure):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    assert step.data.dir and step.output.dir
    data_dir = step.data.dir
    writer = data_dir / "spef_writer"
    writer.mkdir(parents=True)
    source = writer / "gcd_best.spef"
    content = b"*SPEF header\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n"
    source.write_bytes(content)
    electrical = spef_io.read_spef_electrical_summary(source)
    assert electrical is not None
    entry = {
        "file": source.name,
        "stem": source.stem,
        "corner": "best",
        "size_bytes": len(content),
        "compressed": False,
        **electrical,
    }
    summary = json.dumps({"schema_version": 1, "design": "gcd", "corners": [entry]})
    staged = writer / "rcx_summary.json"
    staged.write_text(summary)
    assert ecc_runner.copy_rcx_spef_outputs(workspace, step)

    def init_rcx(**kwargs):
        shutil.rmtree(data_dir)
        writer.mkdir(parents=True)
        return True

    def run_rcx():
        source.write_bytes(b"truncated")
        staged.write_text(summary)
        return failure != "extraction"

    module: Any = FakeRcxModule()
    module.init_rcx = init_rcx
    module.run_rcx = run_rcx
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: _fake_subflow())
    assert not ecc_runner.run_rcx(workspace, step, module)
    assert (step.output.dir / source.name).read_bytes() == content
    assert (step.output.dir.parent / "feature/rcx_summary.json").read_text() == summary


def test_run_rcx_config_failure_stops_before_native_initialization(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=Mock())
    step = _make_rcx_step(tmp_path)
    config = tmp_path / "rcx.json"
    config.write_text("{}", encoding="utf-8")
    workspace.config["rcx"] = config
    module: Any = FakeRcxModule()
    sub_flow = Mock()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)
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
    monkeypatch.setattr(ecc_runner, "EccSubFlow", Mock())
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "save_rcx_spef_feature_facts", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_rcx(workspace, step, module)
    assert json.loads(config.read_text()) == original
    assert step.output.spef == [step.output.dir / "gcd_TYPICAL_25C.spef.gz"]


def test_run_rcx_wipes_stale_spef_and_fails_when_extraction_produces_nothing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    stale_summary = spef_writer / "rcx_summary.json"
    stale_summary.write_text("stale summary")
    stale_spef = spef_writer / "stale.spef"
    stale_spef.write_text("*SPEF\nstale\n", encoding="utf-8")
    module: Any = FakeRcxModule()
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert not stale_spef.exists()
    assert not stale_summary.exists()
    assert not (tmp_path / "rcx_ecc" / "output" / "stale.spef").exists()
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_fails_when_spef_writer_dir_is_missing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule()
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates
