import copy
import json
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import EccOutput, EccStep, StateEnum, Workspace
from chipcompiler.data.workspace import Flow
from chipcompiler.engine import rerun
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.flow.waiver import mark_step_skipped
from test.flow_fixture import step_fields


def _make_run_flow(tmp_path, steps, tools_by_name=None) -> Any:
    """EngineFlow over a persisted flow.json plus aligned workspace steps."""
    tools_by_name = tools_by_name or {}
    home = tmp_path / "home"
    home.mkdir()
    workspace = Workspace(directory=tmp_path, flow=Flow(path=home / "flow.json"))
    engine_flow = EngineFlow(workspace)
    engine_flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": tools_by_name.get(name, "ecc"),
                "state": state,
                "runtime": "",
                "peak memory (mb)": 0,
                "info": {},
                **step_fields(name, tools_by_name.get(name, "ecc")),
            }
            for name, state in steps
        ],
    }
    engine_flow.save()
    engine_flow.workspace_steps = []
    for name, _state in steps:
        directory = tmp_path / f"{name}_ecc"
        engine_flow.workspace_steps.append(
            EccStep(
                name=name,
                tool=tools_by_name.get(name, "ecc"),
                directory=directory,
                output=EccOutput(dir=directory / "output"),
            )
        )
    return engine_flow


def _fake_execution(engine_flow, monkeypatch, outcomes=None):
    calls = []
    outcomes = outcomes or {}

    def run_step(workspace_step, *, rerun=False, observer: Any = None):
        calls.append((workspace_step.name, rerun))
        state = outcomes.get(workspace_step.name, StateEnum.Success)
        # Simulate lifecycle: Unstart/Incomplete → Ongoing → target state
        engine_flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Ongoing)
        engine_flow.set_state(workspace_step.name, workspace_step.tool, state)
        return state

    monkeypatch.setattr(engine_flow, "run_step", run_step)
    return calls


def _write_output(engine_flow, name, content="old"):
    step = engine_flow.get_workspace_step(name)
    output_dir = step.output.dir
    output_dir.mkdir(parents=True, exist_ok=True)
    sentinel = output_dir / f"{name}.def.gz"
    sentinel.write_text(content, encoding="utf-8")
    return sentinel


def _flow_states(engine_flow):
    return [step["state"] for step in engine_flow.workspace.flow.data["steps"]]


class TestSelectedStepNames:
    def test_resume_selects_suffix_from_first_non_success(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow) == ["placement", "cts"]

    def test_resume_all_success_selects_nothing(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])

        assert rerun.selected_step_names(flow) == []

    def test_resume_skips_completed_pre_floorplan(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("pre_floorplan", "Success"),
                ("macro_placement", "Unstart"),
                ("post_floorplan", "Unstart"),
            ],
        )

        assert rerun.selected_step_names(flow) == ["macro_placement", "post_floorplan"]

    def test_resume_reexecutes_legacy_warning_steps(self, tmp_path):
        # The removed terminal Warning state (pre-rework synthesis LEC) is not
        # a finished state: a plain resume re-executes it and its suffix.
        flow = _make_run_flow(
            tmp_path,
            [
                ("synthesis", "Success"),
                ("lec", "Warning"),
                ("floorplan", "Success"),
                ("cts", "Success"),
            ],
        )

        assert rerun.selected_step_names(flow) == ["lec", "floorplan", "cts"]

    def test_only_legacy_warning_step_does_not_require_force(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("lec", "Warning")])

        assert rerun.selected_step_names(flow, only="lec") == ["lec"]

    def test_a_range_ending_at_a_step_keeps_its_inserted_check(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("placement", "Success"),
                ("cts", "Success"),
                ("lec@cts", "Success"),
                ("legalization", "Success"),
            ],
            tools_by_name={"lec@cts": "kepler_formal"},
        )

        assert (
            rerun.selected_step_names(flow, from_step="placement", through="cts"),
            rerun.selected_step_names(flow, only="cts", force=True),
        ) == (["placement", "cts", "lec@cts"], ["cts"])

    def test_resume_still_selects_incomplete_suffix(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow) == ["placement", "cts"]

    def test_resume_omits_deliberate_skip(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("lvs", "Incomplete"), ("post_route_lec", "Unstart"), ("routing", "Success")],
        )
        mark_step_skipped(flow.workspace, "post_route_lec", "formal difference in input netlist")

        assert rerun.selected_step_names(flow) == ["lvs", "routing"]
        assert rerun.bounded_resume_names(flow, "routing") == ["lvs", "routing"]

    def test_from_selects_suffix(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow, from_step="placement") == ["placement", "cts"]

    def test_from_through_selects_an_inclusive_bounded_range(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow, from_step="placement", through="placement") == [
            "placement"
        ]

    def test_only_success_step_requires_force(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])

        assert rerun.selected_step_names(flow, only="placement") == []
        assert rerun.selected_step_names(flow, only="placement", force=True) == ["placement"]

    def test_unknown_step_lists_available_names(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success"), ("cts", "Unstart")])

        with pytest.raises(ValueError, match="placement.*cts"):
            rerun.selected_step_names(flow, only="bogus")


class TestRunFrom:
    @pytest.mark.parametrize("name", ["placement", "sta"])
    def test_prepare_resets_only_the_executing_step_before_dispatch(
        self, tmp_path, monkeypatch, name
    ):
        from chipcompiler.tools.ecc.builder import build_step, build_step_space

        flow = _make_run_flow(tmp_path, [(name, "Success"), ("harden", "Success")])
        step = build_step(flow.workspace, name, None, None)
        flow.workspace_steps[0] = step
        build_step_space(step)
        root = step.directory
        assert root is not None
        subflow = root / "subflow.json"
        step.subflow.steps = [{"name": "load data", "state": "Success", "runtime": "1s"}]
        subflow.write_text(json.dumps({"steps": step.subflow.steps}))
        stale = [root / "analysis/qor_metrics.json", root / "checklist.json"]
        keep = [root / "analysis/notes.txt"]
        if name == "sta":
            keep.append(root / "report/notes/review/README.md")
            keep.append(root / "report/notes_2026/review/baseline.sdf.gz")
            evidence = {"path": "report/OLD_125/RCworst/qor_summary.rpt"}
            checklist = {"checklist": [{"evidence": [evidence]}]}
            (root / "checklist.json").write_text(json.dumps(checklist))
            stale.extend([root / "feature/sta.step.json", root / "log/sta-corner-1.log"])
            stale.append(root / evidence["path"])
        for path in [*stale, *keep]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        stale.append(_write_output(flow, name))
        downstream = _write_output(flow, "harden")

        def run_step(current, **kwargs):
            assert not any(path.exists() for path in stale)
            assert all(path.is_file() for path in keep)
            expected = {
                "name": "load data",
                "state": "Unstart",
                "runtime": "",
                "peak memory (mb)": 0,
                "info": {},
            }
            assert current.subflow.steps == json.loads(subflow.read_text())["steps"] == [expected]
            flow.set_state(name, "ecc", StateEnum.Ongoing)
            flow.set_state(name, "ecc", StateEnum.Imcomplete)
            return StateEnum.Imcomplete

        monkeypatch.setattr(flow, "run_step", run_step)
        assert rerun.run_from(flow, name).failed == name
        assert _flow_states(flow) == ["Incomplete", "Unstart"]
        assert downstream.read_text() == "old"

    def test_prepare_skips_links_and_noncanonical_subflow(self, tmp_path, monkeypatch):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        step = flow.workspace_steps[0]
        step.directory.mkdir()
        external = tmp_path / "subflow.json"
        external.write_text('{"steps": [{"state": "Success"}]}')
        step.subflow.path = external
        (step.directory / "analysis").symlink_to(tmp_path)
        checklist = step.directory / "checklist.json"
        checklist.symlink_to(external)
        _fake_execution(flow, monkeypatch)
        assert rerun.run_from(flow, "placement").ok
        assert json.loads(external.read_text()) == {"steps": [{"state": "Success"}]}
        assert checklist.is_symlink()

    def test_reexecutes_suffix_and_clears_only_executed_outputs(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )
        keep = _write_output(flow, "synthesis")
        stale_place = _write_output(flow, "placement")
        stale_cts = _write_output(flow, "cts")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_from(flow, "placement")

        assert result.ok
        assert result.executed == ("placement", "cts")
        assert result.failed is None
        assert calls == [("placement", True), ("cts", True)]
        assert keep.read_text(encoding="utf-8") == "old"
        assert not stale_place.exists()
        assert not stale_cts.exists()

    def test_bounded_range_marks_downstream_stale_without_deleting_its_output(
        self, monkeypatch, tmp_path
    ):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )
        stale_place = _write_output(flow, "placement")
        retained_cts = _write_output(flow, "cts")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_from(flow, "placement", through="placement")

        assert result.ok
        assert calls == [("placement", True)]
        assert not stale_place.exists()
        assert retained_cts.read_text(encoding="utf-8") == "old"
        assert _flow_states(flow) == ["Success", "Success", "Unstart"]

    def test_failure_stops_suffix_and_keeps_downstream_output(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("placement", "Success"), ("cts", "Success"), ("routing", "Success")],
        )
        route_output = _write_output(flow, "routing")
        calls = _fake_execution(flow, monkeypatch, outcomes={"cts": StateEnum.Imcomplete})

        result = rerun.run_from(flow, "placement")

        assert not result.ok
        assert result.executed == ("placement",)
        assert result.failed == "cts"
        assert calls == [("placement", True), ("cts", True)]
        assert _flow_states(flow) == ["Success", "Incomplete", "Unstart"]
        assert route_output.read_text(encoding="utf-8") == "old"

    def test_suffix_invalidation_is_persisted_before_execution(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )
        persisted = []

        def run_step(workspace_step, *, rerun=False, observer: Any = None):
            disk = json.loads(flow.workspace.flow.path.read_text(encoding="utf-8"))
            persisted.append([step["state"] for step in disk["steps"]])
            flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Ongoing)
            flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Success)
            return StateEnum.Success

        monkeypatch.setattr(flow, "run_step", run_step)

        assert rerun.run_from(flow, "placement").ok
        # the suffix is already persisted Unstart when the first selected step runs
        assert persisted[0] == ["Success", "Unstart", "Unstart"]

    def test_failed_invalidation_save_refuses_to_modify_outputs(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success"), ("cts", "Success")])
        sentinel = _write_output(flow, "placement")
        original = flow.workspace.flow.path.read_bytes()
        monkeypatch.setattr(flow, "save", lambda: False)

        with pytest.raises(ValueError, match="refusing to modify outputs"):
            rerun.run_from(flow, "placement")

        assert flow.workspace.flow.path.read_bytes() == original
        assert sentinel.read_text(encoding="utf-8") == "old"

    def test_unknown_step_does_not_mutate_workspace(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        sentinel = _write_output(flow, "placement")
        original = flow.workspace.flow.path.read_bytes()
        original_data = copy.deepcopy(flow.workspace.flow.data)

        with pytest.raises(ValueError, match="unknown step"):
            rerun.run_from(flow, "bogus")

        assert flow.workspace.flow.path.read_bytes() == original
        assert flow.workspace.flow.data == original_data
        assert sentinel.read_text(encoding="utf-8") == "old"

    def test_missing_workspace_step_breaks_the_chain_and_is_rejected(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("synthesis", "Success"), ("placement", "Success")])
        flow.workspace_steps = flow.workspace_steps[1:]
        original = flow.workspace.flow.path.read_bytes()
        original_data = copy.deepcopy(flow.workspace.flow.data)

        with pytest.raises(ValueError, match="synthesis"):
            rerun.run_from(flow, "placement")

        assert flow.workspace.flow.path.read_bytes() == original
        assert flow.workspace.flow.data == original_data

    def test_non_canonical_output_is_rejected_before_mutation(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        outside = tmp_path / "outside"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        flow.workspace_steps[0].output.dir = outside
        original = flow.workspace.flow.path.read_bytes()
        original_data = copy.deepcopy(flow.workspace.flow.data)

        with pytest.raises(ValueError, match="canonical"):
            rerun.run_from(flow, "placement")

        assert flow.workspace.flow.path.read_bytes() == original
        assert flow.workspace.flow.data == original_data
        assert sentinel.read_text(encoding="utf-8") == "keep"

    def test_closes_inherited_db_engine_before_running(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        closed = []
        flow.engine_db = SimpleNamespace(close=lambda: closed.append(True))
        _fake_execution(flow, monkeypatch)

        assert rerun.run_from(flow, "placement").ok
        assert closed == [True]


class TestRunOnly:
    def test_successful_step_without_force_is_noop(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success"), ("cts", "Success")])
        sentinel = _write_output(flow, "placement")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_only(flow, "placement")

        assert result.ok
        assert result.executed == ()
        assert calls == []
        assert _flow_states(flow) == ["Success", "Success"]
        assert sentinel.read_text(encoding="utf-8") == "old"

    def test_force_reruns_and_invalidates_downstream(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success"), ("cts", "Success")])
        stale_place = _write_output(flow, "placement")
        keep_cts = _write_output(flow, "cts")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_only(flow, "placement", force=True)

        assert result.ok
        assert result.executed == ("placement",)
        assert calls == [("placement", True)]
        assert _flow_states(flow) == ["Success", "Unstart"]
        assert not stale_place.exists()
        assert keep_cts.read_text(encoding="utf-8") == "old"

    @pytest.mark.parametrize(
        ("selected", "expected"),
        [
            # sta read RCX's parasitics; Harden ran before steps answered.
            ("rcx", ["Success", "Success", "Success", "Unstart", "Unstart"]),
            # Nothing that answered was built on drc.
            ("drc", ["Success", "Success", "Success", "Success", "Unstart"]),
        ],
    )
    def test_force_invalidates_only_later_steps_built_on_the_selected_step(
        self, monkeypatch, tmp_path, selected, expected
    ):
        from chipcompiler.data.handshake import load_response
        from chipcompiler.data.types import AnalysisData
        from test.data.handshake.helpers import answer

        names = ("filler", "drc", "rcx", "sta", "harden")
        flow = _make_run_flow(tmp_path, [(name, "Success") for name in names])
        filler = ("filler_ecc", "filler-1")
        answer(tmp_path, "filler_ecc", "filler-1")
        answer(tmp_path, "drc_ecc", "drc-1", filler)
        answer(tmp_path, "rcx_ecc", "rcx-1", filler)
        answer(
            tmp_path,
            "sta_ecc",
            "sta-1",
            filler,
            upstream={AnalysisData.PARASITICS: ("rcx_ecc", "rcx-1")},
        )
        _fake_execution(flow, monkeypatch)

        result = rerun.run_only(flow, selected, force=True)

        assert result.executed == (selected,)
        assert _flow_states(flow) == expected
        # The rerun step's previous response was removed before it ran.
        assert load_response(tmp_path / f"{selected}_ecc") is None

    def test_non_success_step_runs_without_force(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Incomplete")])
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_only(flow, "placement")

        assert result.ok
        assert result.executed == ("placement",)
        assert calls == [("placement", True)]

    def test_failed_rcx_rerun_clears_old_spefs_and_summary(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("rcx", "Success")])
        step = flow.workspace_steps[0]
        step.output.dir.mkdir(parents=True)
        (step.output.dir / "slow.spef").touch()
        (step.output.dir / "fast.spef.gz").touch()
        step.feature.dir = step.directory / "feature"
        step.feature.dir.mkdir()
        summary = step.feature.dir / "rcx_summary.json"
        summary.write_text("{}")
        _fake_execution(flow, monkeypatch, outcomes={"rcx": StateEnum.Incomplete})

        result = rerun.run_only(flow, "rcx", force=True)

        assert result.failed == "rcx"
        assert list(step.output.dir.iterdir()) == []
        assert not summary.exists()

    def test_rcx_rerun_clears_summary_even_if_subflow_reset_fails(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("rcx", "Success")])
        step = flow.workspace_steps[0]
        step.feature.dir = step.directory / "feature"
        step.feature.dir.mkdir(parents=True)
        summary = step.feature.dir / "rcx_summary.json"
        summary.write_text("{}")
        step.subflow.path = step.directory / "subflow.json"
        step.subflow.path.touch()

        def fail_reset(step):
            raise OSError("subflow reset failed")

        monkeypatch.setattr("chipcompiler.engine.workspace.reset._reset_step_subflow", fail_reset)
        with pytest.raises(OSError, match="subflow reset failed"):
            rerun.run_only(flow, "rcx", force=True)

        assert not summary.exists()

    def test_failure_reports_failed_step(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Incomplete")])
        _fake_execution(flow, monkeypatch, outcomes={"placement": StateEnum.Imcomplete})

        result = rerun.run_only(flow, "placement")

        assert not result.ok
        assert result.executed == ()
        assert result.failed == "placement"
        assert _flow_states(flow) == ["Incomplete"]


class TestRunResume:
    def test_reruns_suffix_from_first_non_success(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Success")],
        )
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_resume(flow)

        assert result.ok
        assert result.executed == ("placement", "cts")
        assert calls == [("placement", True), ("cts", True)]

    @pytest.mark.parametrize("through,executed", [("synthesis", ()), ("placement", ("placement",))])
    def test_bounded_resume_stops_at_requested_step(self, monkeypatch, tmp_path, through, executed):
        flow = _make_run_flow(
            tmp_path, [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Unstart")]
        )
        calls = _fake_execution(flow, monkeypatch)
        assert rerun.run_resume(flow, through=through).executed == executed
        assert calls == [(step, True) for step in executed]

    def test_all_success_is_noop(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_resume(flow)

        assert result.ok
        assert result.executed == ()
        assert calls == []

    def test_preserves_deliberate_skip_and_reruns_later_steps(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("lvs", "Incomplete"), ("post_route_lec", "Unstart"), ("routing", "Unstart")],
        )
        mark_step_skipped(flow.workspace, "post_route_lec", "formal difference in input netlist")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_resume(flow)

        assert result.ok
        assert result.executed == ("lvs", "routing")
        assert calls == [("lvs", True), ("routing", True)]
        assert _flow_states(flow) == ["Success", "Skipped", "Success"]
        assert flow.workspace.flow.steps()[1]["skip_reason"] == "formal difference in input netlist"

    def test_forwards_progress_events_to_event_sink(self, monkeypatch, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Incomplete")])
        calls = []

        class Sink:
            def on_execution_started(self, intent, step_ids):
                calls.append(("execution_started", intent, step_ids))

            def on_step_started(self, step):
                calls.append(("step_started", step.name))

            def on_step_completed(self, step, state, error=None):
                calls.append(("step_completed", step.name, state.value, error))

            def on_execution_finished(self, state, error):
                calls.append(("execution_finished", state, error))

        def run_step(workspace_step, *, rerun=False, observer: Any = None):
            flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Ongoing)
            observer.on_step_started(workspace_step)
            flow.set_state(workspace_step.name, workspace_step.tool, StateEnum.Success)
            observer.on_step_completed(workspace_step, StateEnum.Success, None)
            return StateEnum.Success

        monkeypatch.setattr(flow, "run_step", run_step)

        result = rerun.run_resume(flow, event_sink=Sink())

        assert result.ok
        assert calls == [
            ("execution_started", "rerun", ("placement",)),
            ("step_started", "placement"),
            ("step_completed", "placement", "Success", None),
            ("execution_finished", "Success", None),
        ]


@pytest.mark.parametrize("selector", ["from", "only", "resume"])
def test_rerun_never_initializes_native_db_or_redirects_in_parent(monkeypatch, tmp_path, selector):
    from chipcompiler.engine import EngineDB
    from chipcompiler.tools.ecc.module import ECCToolsModule

    flow = _make_run_flow(
        tmp_path,
        [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Incomplete")],
    )
    calls = _fake_execution(flow, monkeypatch)
    redirects = []
    monkeypatch.setattr(
        rerun,
        "redirect_stdio_to_file",
        lambda path: redirects.append(path),
        raising=False,
    )

    def fail_native_init(*_args, **_kwargs):
        raise AssertionError("parent native DB initialization must not run")

    monkeypatch.setattr(EngineDB, "create_db_engine", fail_native_init)
    monkeypatch.setattr(ECCToolsModule, "__init__", fail_native_init)
    monkeypatch.setattr(flow, "init_db_engine_for_step", fail_native_init)

    if selector == "from":
        result = rerun.run_from(flow, "placement")
    elif selector == "only":
        result = rerun.run_only(flow, "placement", force=True)
    else:
        result = rerun.run_resume(flow)

    assert result.ok
    assert redirects == []
    expected = ["placement"] if selector == "only" else ["placement", "cts"]
    assert [name for name, _rerun in calls] == expected


class TestInitDbEngineForStep:
    def test_creates_engine_for_the_selected_step(self, monkeypatch, tmp_path):
        from chipcompiler.engine import EngineDB

        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        created = []

        def create_db_engine(self, step):
            created.append(step)
            return True

        monkeypatch.setattr(EngineDB, "create_db_engine", create_db_engine)
        step = flow.workspace_steps[0]

        assert flow.init_db_engine_for_step(step) is True
        assert created == [step]
        assert isinstance(flow.engine_db, EngineDB)

    def test_reuses_initialized_engine(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])
        engine_db = SimpleNamespace(has_init=lambda: True)
        flow.engine_db = engine_db

        assert flow.init_db_engine_for_step(flow.workspace_steps[0]) is True
        assert flow.engine_db is engine_db

    def test_lec_step_never_initializes_a_native_db(self, tmp_path, monkeypatch):
        from chipcompiler.engine import EngineDB

        # LEC compares netlists and has no ECC DB: explicit reruns
        # (--only lec@cts) must not build one from the LEC workspace.
        flow = _make_run_flow(
            tmp_path, [("lec@cts", "Incomplete")], tools_by_name={"lec@cts": "kepler_formal"}
        )
        created = []

        def create_db_engine(self, step):
            created.append(step)
            return True

        monkeypatch.setattr(EngineDB, "create_db_engine", create_db_engine)

        assert flow.init_db_engine_for_step(flow.workspace_steps[0]) is True
        assert created == []


class TestBoundedResume:
    def test_resume_bounded_to_target_end_keeps_beyond_target_outputs(self, monkeypatch, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("synthesis", "Success"),
                ("routing", "Incomplete"),
                ("filler", "Unstart"),
                ("rcx", "Success"),
                ("sta", "Success"),
            ],
        )
        keep_rcx = _write_output(flow, "rcx")
        keep_sta = _write_output(flow, "sta")
        calls = _fake_execution(flow, monkeypatch)

        result = rerun.run_resume(flow, through="filler")

        assert result.ok
        assert result.executed == ("routing", "filler")
        assert calls == [("routing", True), ("filler", True)]
        # Beyond-target steps were neither invalidated nor re-executed.
        assert keep_rcx.read_text(encoding="utf-8") == "old"
        assert keep_sta.read_text(encoding="utf-8") == "old"

    def test_bounded_resume_names_stop_at_the_target_end(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("synthesis", "Success"),
                ("routing", "Incomplete"),
                ("filler", "Unstart"),
                ("rcx", "Success"),
                ("sta", "Success"),
            ],
        )

        assert rerun.bounded_resume_names(flow, "filler") == ["routing", "filler"]
        # The first non-Success step lies beyond the target: nothing to do.
        assert rerun.bounded_resume_names(flow, "synthesis") == []
