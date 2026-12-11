"""Flow-level recovery invariants: a killed run never succeeds on stale data.

Track 1 (verification) proofs that sit above the unit tests:

- an interrupted flow recovers every running step and a resume re-executes
  from the recovered step, for every step of the flow;
- no step is ever left ``Ongoing`` after recovery;
- a step whose upstream run the ledger does not claim fails closed instead
  of succeeding on the upstream's leftover files (the worker request carries
  no accepted link).

The worker-level attempt rules live in
``test/engine/test_step_subprocess_attempts.py`` and the request guard in
``test/data/handshake/test_request.py``; this module proves them end to end
against a persisted flow.
"""

from pathlib import Path
from typing import Any

from chipcompiler.data import EccOutput, EccStep, StateEnum, Workspace
from chipcompiler.data.handshake import missing_design_data
from chipcompiler.data.handshake.request import build_step_request
from chipcompiler.data.workspace import Flow
from chipcompiler.engine import rerun
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.interrupted_run import recover_interrupted_run
from test.flow_fixture import publish_response, step_fields

_STEPS = ("synthesis", "pre_floorplan", "placement", "cts")


def _workspace(tmp_path: Path) -> Workspace:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return Workspace(
        directory=tmp_path,
        flow=Flow(path=home / "flow.json"),
    )


def _engine_flow(tmp_path: Path, states: dict[str, str], running: str | None = None) -> EngineFlow:
    """EngineFlow over a persisted ledger whose step *states* are given.

    The running step *running* carries the execution marker a parent writes
    before it starts the step: the sign a killed run left behind.
    """
    workspace = _workspace(tmp_path)
    flow = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": "ecc",
                "state": states.get(name, StateEnum.Unstart.value),
                "runtime": "",
                "peak memory (mb)": 0,
                "info": (
                    {"execution": {"schema_version": 1, "run_id": "run-1", "started_at": 1.0}}
                    if name == running
                    else {}
                ),
                **step_fields(name, "ecc"),
            }
            for name in _STEPS
        ],
    }
    flow.save()
    flow.workspace_steps = []
    for name in _STEPS:
        directory = tmp_path / f"{name}_ecc"
        directory.mkdir(exist_ok=True)
        flow.workspace_steps.append(
            EccStep(
                name=name,
                tool="ecc",
                directory=directory,
                output=EccOutput(dir=directory / "output"),
            )
        )
    return flow


def _seed_outputs(flow: EngineFlow, name: str, content: str = "old") -> Path:
    step = flow.get_workspace_step(name)
    assert step is not None
    output_dir = step.output.dir
    assert output_dir is not None
    output_dir.mkdir(parents=True, exist_ok=True)
    sentinel = output_dir / f"{name}.def.gz"
    sentinel.write_text(content, encoding="utf-8")
    return sentinel


def _fake_execution(engine_flow: EngineFlow, monkeypatch, outcomes=None) -> list[str]:
    """EngineFlow.run_step stand-in that records the executed step names."""
    calls: list[str] = []
    outcomes = outcomes or {}

    def run_step(workspace_step, *, rerun: bool = False, observer: Any = None):
        calls.append(workspace_step.name)
        state = outcomes.get(workspace_step.name, StateEnum.Success)
        engine_flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Ongoing)
        engine_flow.set_state(workspace_step.name, workspace_step.tool, state)
        return state

    monkeypatch.setattr(engine_flow, "run_step", run_step)
    return calls


def _state(flow: EngineFlow, name: str) -> str:
    record = flow.get_step(name, "ecc")
    assert record is not None
    return str(record["state"])


class TestInterruptedRunRecovery:
    def test_recovery_marks_the_running_step_incomplete_for_every_step(self, tmp_path):
        for running in _STEPS:
            flow = _engine_flow(
                tmp_path / running,
                {name: StateEnum.Success.value for name in _STEPS[: _STEPS.index(running)]}
                | {running: StateEnum.Ongoing.value},
                running=running,
            )

            recovered = recover_interrupted_run(
                flow.workspace.directory, run_id="run-1", allow_markerless=False
            )

            assert recovered == (running,), running
            # Recovery writes the ledger file itself; reload to see it.
            assert flow.load() is True
            assert _state(flow, running) == StateEnum.Imcomplete.value
            # A killed run leaves nothing running behind.
            assert not any(
                step.get("state") == StateEnum.Ongoing.value for step in flow.workspace.flow.steps()
            )
            # Recovery consumes the marker so a second pass is a no-op.
            record = flow.get_step(running, "ecc")
            assert record is not None and "execution" not in (record.get("info") or {})
            assert (
                recover_interrupted_run(
                    flow.workspace.directory, run_id="run-1", allow_markerless=False
                )
                == ()
            )

    def test_resume_reexecutes_from_the_recovered_step(self, tmp_path, monkeypatch):
        flow = _engine_flow(
            tmp_path,
            {
                "synthesis": StateEnum.Success.value,
                "pre_floorplan": StateEnum.Success.value,
                "placement": StateEnum.Ongoing.value,
            },
            running="placement",
        )
        _seed_outputs(flow, "synthesis")
        _seed_outputs(flow, "placement", content="partial")
        recovered = recover_interrupted_run(
            flow.workspace.directory, run_id="run-1", allow_markerless=False
        )
        assert recovered == ("placement",)

        calls = _fake_execution(flow, monkeypatch)

        assert rerun.run_resume(flow).ok is True

        # The resumed run starts at the recovered step and rewrites its outputs.
        assert calls == ["placement", "cts"]
        assert _state(flow, "placement") == StateEnum.Success.value
        assert _state(flow, "cts") == StateEnum.Success.value


class TestNoStaleArtifacts:
    def test_a_step_cannot_succeed_on_files_of_a_run_the_ledger_does_not_claim(
        self, tmp_path, monkeypatch
    ):
        """The leftover outputs of an unclaimed upstream run feed nobody.

        The files are on disk and readable; only the ledger keeps the flow
        honest, and the worker request carries no accepted link for them.
        """
        flow = _engine_flow(
            tmp_path,
            {
                "synthesis": StateEnum.Success.value,
                "pre_floorplan": StateEnum.Ongoing.value,
            },
            running="pre_floorplan",
        )
        # A previous generation left full outputs and a successful response
        # behind for the killed step.
        _seed_outputs(flow, "pre_floorplan", content="stale-from-old-run")
        publish_response(tmp_path, "pre_floorplan_ecc")
        recovered = recover_interrupted_run(
            flow.workspace.directory, run_id="run-1", allow_markerless=False
        )
        assert recovered == ("pre_floorplan",)
        assert flow.load() is True
        assert _state(flow, "pre_floorplan") == StateEnum.Imcomplete.value

        flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
        placement = flow.get_workspace_step("placement")
        assert placement is not None
        request = build_step_request(
            Path(flow.workspace.directory),
            flow.workspace.flow.steps(),
            placement,
            attempt_id="attempt-placement",
            layout_image=False,
        )

        # The design source is the killed step: its run is not claimed, so the
        # request links it unanswered and the worker refuses the missing data.
        assert request.design_source is not None
        assert request.design_source.attempt_id is None
        assert missing_design_data(request, placement, declared_spef=None)

    def test_failed_rerun_leaves_built_on_steps_unstarted(self, tmp_path, monkeypatch):
        flow = _engine_flow(
            tmp_path,
            {name: StateEnum.Success.value for name in _STEPS},
        )
        for name in _STEPS:
            _seed_outputs(flow, name)
            publish_response(tmp_path, f"{name}_ecc")

        calls = _fake_execution(flow, monkeypatch, outcomes={"pre_floorplan": StateEnum.Imcomplete})

        assert rerun.run_from(flow, "pre_floorplan").ok is False

        # The failed step is Incomplete and its suffix may not keep claiming
        # results built on the run that no longer exists.
        assert _state(flow, "pre_floorplan") == StateEnum.Imcomplete.value
        assert _state(flow, "placement") != StateEnum.Success.value
        assert _state(flow, "cts") != StateEnum.Success.value
        assert calls == ["pre_floorplan"]

        # A resume that fails again still cannot surface a stale success.
        calls = _fake_execution(flow, monkeypatch, outcomes={"pre_floorplan": StateEnum.Imcomplete})
        assert rerun.run_resume(flow).ok is False
        assert _state(flow, "placement") != StateEnum.Success.value
        assert _state(flow, "cts") != StateEnum.Success.value
