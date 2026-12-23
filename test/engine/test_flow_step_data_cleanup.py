from dataclasses import fields, replace
from types import SimpleNamespace

import pytest

from chipcompiler.data import StateEnum
from chipcompiler.engine.flow.step_data_cleanup import PublicationReceipt, cleanup_step_data


@pytest.fixture
def attempt(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_KEEP_STEP_DATA", raising=False)
    root = tmp_path / "18_sta_ecc"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "scratch").write_text("work")
    workspace = SimpleNamespace(directory=tmp_path, parameters=SimpleNamespace(data={}))
    step = SimpleNamespace(name="sta", directory=root, data=SimpleNamespace(dir=data))
    receipt = PublicationReceipt(**{f.name: True for f in fields(PublicationReceipt)})
    return workspace, step, receipt


def test_only_clean_commit_retires_owned_data(attempt):
    workspace, step, receipt = attempt
    data = step.data.dir
    previous = data.stat().st_ino
    for f in fields(receipt):
        cleanup_step_data(workspace, step, StateEnum.Success, replace(receipt, **{f.name: False}))
        assert (data / "scratch").is_file()
    cleanup_step_data(workspace, step, StateEnum.Success, receipt)
    assert list(data.iterdir()) == []
    assert data.stat().st_ino != previous
    assert list(step.directory.iterdir()) == [data]


@pytest.mark.parametrize(
    "case", ["Incomplete", "Invalid", "env", "param", "symlink", "outside", "defview"]
)
def test_retains_diagnostics_and_unowned_paths(attempt, case, monkeypatch):
    workspace, step, receipt = attempt
    data = step.data.dir
    match case:
        case "env":
            monkeypatch.setenv("ECC_KEEP_STEP_DATA", "1")
        case "param":
            workspace.parameters.data["keep_step_data"] = True
        case "symlink":
            real = data.rename(data.with_name("other"))
            data.symlink_to(real, target_is_directory=True)
        case "outside":
            step.directory = workspace.directory / "other"
        case "defview":
            step.name = "defview"
    state = StateEnum(case) if case in {"Incomplete", "Invalid"} else StateEnum.Success
    cleanup_step_data(workspace, step, state, receipt)
    assert (data / "scratch").read_text() == "work"


def test_retired_directory_removal_errors_are_nonfatal(attempt, monkeypatch, caplog):
    workspace, step, receipt = attempt

    def fail(*args):
        raise OSError("busy")

    monkeypatch.setattr("chipcompiler.engine.flow.step_data_cleanup.shutil.rmtree", fail)
    cleanup_step_data(workspace, step, StateEnum.Success, receipt)
    assert list(step.data.dir.iterdir()) == []
    assert "busy" in caplog.text


@pytest.mark.parametrize("degraded", [None, "observer", "replay", "qor", "checklist", "display"])
def test_flow_retires_only_after_all_publication_hooks(tmp_path, monkeypatch, degraded):
    import chipcompiler.engine.flow.runner as runner
    from chipcompiler.tools.ecc.builder import build_step, build_step_space
    from test.engine.test_flow_ledger_concurrency import _finished, _flow, _on_disk

    monkeypatch.delenv("ECC_KEEP_STEP_DATA", raising=False)
    flow = _flow(tmp_path, ["drc"])
    step = build_step(flow.workspace, "drc", None, None)
    build_step_space(step)
    assert step.data.dir
    raw = step.data.dir / "scratch"
    raw.write_text("work")
    observed = []

    def on_commit(*args):
        observed.append((_on_disk(flow)[0]["state"], raw.read_text()))
        if degraded == "observer":
            raise OSError("snapshot")

    result = replace(_finished(), publication_degraded=degraded == "display")
    monkeypatch.setattr(type(flow), "check_step_result", lambda *args, **kwargs: True)
    monkeypatch.setattr(runner, "execute_tool_step", lambda *args, **kwargs: result)
    monkeypatch.setattr(runner, "_save_step_qor_facts", lambda *args, **kwargs: True)
    monkeypatch.setattr(runner, "_refresh_qor_report", lambda *args: degraded != "qor")
    monkeypatch.setattr(runner, "_refresh_signoff_checklist", lambda *args: degraded != "checklist")
    monkeypatch.setattr(runner, "_sync_step_checklist", lambda *args: {"status": "passed"})
    monkeypatch.setattr("chipcompiler.replay.completion.prepare", lambda *args: "attempt")
    monkeypatch.setattr(
        "chipcompiler.replay.completion.finalize", lambda *args, **kw: degraded != "replay"
    )
    assert (
        flow.run_step(step, observer=SimpleNamespace(on_step_completed=on_commit))
        == StateEnum.Success
    )
    assert observed == [("Success", "work")]
    assert raw.exists() == bool(degraded)
