"""Each step's run results live in its step directory; flow.json indexes them."""

import json
from types import SimpleNamespace

from chipcompiler.data import StateEnum, Workspace
from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.flow.ledger import save_ledger, set_flow_state
from chipcompiler.data.step.failure import StepFailure
from chipcompiler.data.step.notices import StepNotice
from chipcompiler.data.step.results import STATE_FILE
from chipcompiler.data.workspace import Flow
from chipcompiler.engine.flow.completion import reset_unfinished_terminal_state
from chipcompiler.engine.flow.runner import EngineFlow
from test.flow_fixture import step_fields


def _flow(tmp_path, *steps: tuple[str, str]) -> EngineFlow:
    """A saved ledger whose step directories exist, with the given states."""
    workspace = Workspace(directory=tmp_path, flow=Flow(path=tmp_path / "home" / "flow.json"))
    (tmp_path / "home").mkdir()
    flow = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            flow.init_flow_step(name, "ecc", state, index=index)
            for index, (name, state) in enumerate(steps, start=1)
        ],
    }
    for record in flow.workspace.flow.steps():
        (tmp_path / str(record.get("directory"))).mkdir()
    assert flow.save()
    return flow


def _state_file(tmp_path, directory: str) -> dict:
    return json.loads((tmp_path / directory / STATE_FILE).read_text(encoding="utf-8"))


def test_saving_the_ledger_writes_each_step_results_into_its_directory(tmp_path):
    flow = _flow(tmp_path, ("routing", "Success"), ("filler", "Unstart"))
    route = flow.get_step("routing", "ecc")
    assert route is not None
    route["runtime"] = "0:1:5"
    route["info"] = {"execution": {"started_at": 1.0}, "golden_verilog": "kept.v"}

    assert flow.save()

    assert _state_file(tmp_path, "01_routing_ecc") == {
        "schema_version": 1,
        "step": "routing",
        "tool": "ecc",
        "state": "Success",
        "runtime": "0:1:5",
        "peak memory (mb)": 0,
        "run_markers": {"execution": {"started_at": 1.0}},
    }
    assert _state_file(tmp_path, "02_filler_ecc")["state"] == "Unstart"


def test_steps_without_a_directory_keep_their_results_in_the_ledger_only(tmp_path):
    flow = _flow(tmp_path, ("routing", "Success"))
    flow.add_step("filler", "ecc", StateEnum.Unstart)

    assert not (tmp_path / "02_filler_ecc").exists()
    assert load_flow_document(flow.workspace.flow.path).get("steps", [])[1]["state"] == "Unstart"


def test_an_interrupted_save_resolves_to_the_step_directories(tmp_path):
    flow = _flow(tmp_path, ("routing", "Ongoing"))
    ledger = (tmp_path / "home" / "flow.json").read_text(encoding="utf-8")
    assert set_flow_state(flow.workspace.flow, "routing", "ecc", StateEnum.Success, runtime="0:0:9")
    # The save wrote state.json; flow.json is put back as if the process died
    # before writing it.
    (tmp_path / "home" / "flow.json").write_text(ledger, encoding="utf-8")

    (route,) = load_flow_document(flow.workspace.flow.path).get("steps", [])

    assert (route["state"], route.get("runtime")) == ("Success", "0:0:9")


def test_a_failure_record_lasts_until_the_step_runs_again(tmp_path):
    flow = _flow(tmp_path, ("routing", "Ongoing"))
    failure: StepFailure = {"kind": "tool_crash", "summary": "SIGSEGV", "message": "worker exited"}

    assert set_flow_state(
        flow.workspace.flow, "routing", "ecc", StateEnum.Imcomplete, failure=failure
    )
    assert _state_file(tmp_path, "01_routing_ecc")["failure"] == failure
    (route,) = load_flow_document(flow.workspace.flow.path).get("steps", [])
    assert route.get("failure") == failure

    # What the engine does before it runs the step again.
    reset_unfinished_terminal_state(flow, SimpleNamespace(name="routing", tool="ecc"), "routing")
    assert set_flow_state(flow.workspace.flow, "routing", "ecc", StateEnum.Ongoing)
    assert "failure" not in _state_file(tmp_path, "01_routing_ecc")
    assert "failure" not in flow.workspace.flow.steps()[0]


def test_notices_last_until_the_step_runs_again(tmp_path):
    flow = _flow(tmp_path, ("placement", "Ongoing"))
    notices: list[StepNotice] = [{"code": "place.target_density_ignored", "message": "ignored"}]

    assert set_flow_state(
        flow.workspace.flow, "placement", "ecc", StateEnum.Success, notices=notices
    )
    assert _state_file(tmp_path, "01_placement_ecc")["notices"] == notices

    reset_unfinished_terminal_state(flow, SimpleNamespace(name="placement", tool="ecc"), "x")
    flow.workspace.flow.steps()[0]["state"] = "Unstart"
    assert set_flow_state(flow.workspace.flow, "placement", "ecc", StateEnum.Ongoing)
    assert "notices" not in _state_file(tmp_path, "01_placement_ecc")


def test_a_ledger_edited_by_another_writer_keeps_its_results(tmp_path):
    flow = _flow(tmp_path, ("routing", "Success"))
    path = tmp_path / "home" / "flow.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["steps"][0]["state"] = "Unstart"  # e.g. ECOS resetting a staged rerun
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = EngineFlow(flow.workspace)

    assert reloaded.workspace.flow.steps()[0]["state"] == "Unstart"
    assert reloaded.save()
    assert _state_file(tmp_path, "01_routing_ecc")["state"] == "Unstart"


def test_a_failed_ledger_write_restores_the_step_results(tmp_path, monkeypatch):
    flow = _flow(tmp_path, ("routing", "Ongoing"))
    before = (tmp_path / "01_routing_ecc" / STATE_FILE).read_text(encoding="utf-8")
    monkeypatch.setattr("chipcompiler.utility.json_write", lambda *_args, **_kwargs: False)

    assert not set_flow_state(flow.workspace.flow, "routing", "ecc", StateEnum.Success)

    assert (tmp_path / "01_routing_ecc" / STATE_FILE).read_text(encoding="utf-8") == before
    assert flow.workspace.flow.steps()[0]["state"] == "Ongoing"


def test_ledgers_outside_a_workspace_home_write_no_step_results(tmp_path):
    path = tmp_path / "notes" / "flow.json"
    path.parent.mkdir()
    (tmp_path / "routing_ecc").mkdir()
    flow = Flow(
        path=path,
        data={
            "schema_version": 3,
            "steps": [
                {
                    "name": "routing",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("routing", "ecc"),
                }
            ],
        },
    )

    assert save_ledger(flow)

    assert not (tmp_path / "routing_ecc" / STATE_FILE).exists()
    assert "step_results_digest" not in json.loads(path.read_text(encoding="utf-8"))
