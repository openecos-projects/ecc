"""What the run event log says of a failed run and of a tool's own decisions."""

import json
from types import SimpleNamespace

from chipcompiler.data import StateEnum
from chipcompiler.engine.events import RunEventLog, events_path

RUN_ID = "9f854bfc-7154-4701-ac23-c36a69397b16"


def _workspace(tmp_path, ledger):
    return SimpleNamespace(directory=str(tmp_path), flow=SimpleNamespace(data={"steps": ledger}))


def _step(tmp_path, name, tool):
    return SimpleNamespace(
        name=name,
        tool=tool,
        directory=tmp_path / name,
        analysis=SimpleNamespace(qor_metrics=None),
        log=SimpleNamespace(file=str(tmp_path / f"{name}.log")),
    )


def _events(tmp_path):
    lines = events_path(tmp_path, RUN_ID).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_the_run_summary_gives_the_reason_the_failed_step_recorded(tmp_path):
    failure = {
        "kind": "tool_crash",
        "summary": "Sizer failed for step preplace: signal=SIGSEGV(11)",
        "message": "preplace(sizer) worker reported failure: step preplace reported failure",
    }
    ledger = [{"name": "preplace", "tool": "sizer", "state": "Incomplete", "failure": failure}]
    log = RunEventLog(_workspace(tmp_path, ledger), RUN_ID)

    log.on_step_completed(_step(tmp_path, "preplace", "sizer"), StateEnum.Imcomplete)
    # The engine's error names the step again and says only that it failed.
    error = "preplace: preplace(sizer) worker reported failure: step preplace reported failure"
    log.on_execution_finished(StateEnum.Imcomplete.value, error)

    finished = _events(tmp_path)[-1]
    assert finished["message"] == (
        "run failed at preplace (tool_crash): Sizer failed for step preplace: signal=SIGSEGV(11)"
    )
    assert finished["data"]["error"] == error


def test_the_run_summary_of_a_step_without_a_failure_record_names_the_step_once(tmp_path):
    ledger = [{"name": "rcx", "tool": "ecc", "state": "Incomplete"}]
    log = RunEventLog(_workspace(tmp_path, ledger), RUN_ID)

    log.on_step_completed(_step(tmp_path, "rcx", "ecc"), StateEnum.Imcomplete)
    log.on_execution_finished(StateEnum.Imcomplete.value, "rcx: rcx(ecc) worker exited with 1.")

    assert _events(tmp_path)[-1]["message"] == "run failed at rcx: rcx(ecc) worker exited with 1."


def test_an_exception_that_stopped_the_run_between_steps_is_its_summary(tmp_path):
    log = RunEventLog(_workspace(tmp_path, []), RUN_ID)

    log.on_execution_finished("Invalid", "cannot write home/flow.json")

    assert _events(tmp_path)[-1]["message"] == "run interrupted: cannot write home/flow.json"


def test_a_notice_about_a_default_is_an_info_event_with_its_numbers(tmp_path):
    notice = {
        "code": "place.target_density_ignored",
        "message": "place.target_density 0.4 (the default) is below the design utilization "
        "0.557, so DreamPlace placed at 0.557 instead.",
        "level": "info",
        "param": "place.target_density",
        "values": {"target": 0.4, "utilization": 0.557},
    }
    ledger = [{"name": "placement", "tool": "dreamplace", "state": "Success", "notices": [notice]}]
    log = RunEventLog(_workspace(tmp_path, ledger), RUN_ID)

    log.on_step_completed(_step(tmp_path, "placement", "dreamplace"), StateEnum.Success)

    event = next(event for event in _events(tmp_path) if event["event"] == "step.notice")
    assert (event["level"], event["message"], event["data"]) == (
        "info",
        f"placement (dreamplace): {notice['message']}",
        {
            "code": "place.target_density_ignored",
            "param": "place.target_density",
            "values": {"target": 0.4, "utilization": 0.557},
        },
    )
