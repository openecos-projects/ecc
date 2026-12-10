import json
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest

import chipcompiler.engine.flow.runner as flow_module
from chipcompiler import tools
from chipcompiler.data import (
    ChecklistState,
    EccFeature,
    EccOutput,
    EccStep,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepMetrics,
    Workspace,
)
from chipcompiler.engine.flow.completion import sync_step_checklist
from chipcompiler.engine.flow.runner import EngineFlow
from test.flow_fixture import step_directory, step_fields


def test_engine_flow_missing_path_is_not_initialized(tmp_path):
    engine_flow: Any = EngineFlow(Workspace(directory=tmp_path))

    assert engine_flow.has_init() is False


def test_engine_flow_blocks_on_and_writes_compact_checklist_status(tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    engine_flow: Any = EngineFlow(workspace)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Success",
                "checklist_status": {"status": "blocked", "blocked": True},
                **step_fields("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("filler", "ecc"),
            },
        ],
    }
    filler = EccStep(name="filler", directory=tmp_path, tool="ecc")

    assert engine_flow.run_step(filler) == StateEnum.Invalid

    flow_step = engine_flow.get_step("filler", "ecc")
    assert "checklist" not in flow_step
    assert flow_step["checklist_status"] == {
        "status": "blocked",
        "blocked": True,
        "failed_items": ["prerequisite:routing"],
        "source": "home/flow.json",
    }


@pytest.mark.parametrize("blocked_step", [StepEnum.FILLER.value, StepEnum.DRC.value])
def test_checkers_run_past_blocked_checklist_and_gate_next_pnr_step(
    tmp_path, monkeypatch, blocked_step
):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    engine_flow: Any = EngineFlow(workspace)
    names = [
        StepEnum.FILLER.value,
        StepEnum.LVS.value,
        StepEnum.DRC.value,
        StepEnum.ANTENNA_CHECK.value,
        SkippableStepEnum.POST_ROUTE_LEC.value,
        StepEnum.RCX.value,
        StepEnum.STA.value,
        StepEnum.POWER_ANALYSIS.value,
        StepEnum.EMIR.value,
        StepEnum.HARDEN.value,
    ]
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": "ecc",
                "state": "Unstart",
                **step_fields(name, "ecc"),
                **(
                    {"checklist_status": {"status": "blocked", "blocked": True}}
                    if name == blocked_step
                    else {}
                ),
            }
            for name in names
        ],
    }
    engine_flow.workspace_steps = [SimpleNamespace(name=name, tool="ecc") for name in names]
    executed = []

    def run_step(step, **_kwargs):
        blocked_by = engine_flow._blocked_checklist_prerequisite(step)
        executed.append((step.name, blocked_by))
        return StateEnum.Invalid if blocked_by is not None else StateEnum.Success

    monkeypatch.setattr(engine_flow, "_analysis_wave_end", lambda _steps, index: index + 1)
    monkeypatch.setattr(engine_flow, "run_step", run_step)
    monkeypatch.setattr(flow_module, "log_flow", lambda **_kwargs: None)

    assert engine_flow.run_steps() is False
    assert [name for name, _blocked_by in executed] == names
    assert [blocked_by for name, blocked_by in executed if name == StepEnum.HARDEN.value] == [
        blocked_step
    ]


def test_run_step_without_runtime_operation_marker_does_not_expand_function(monkeypatch, tmp_path):
    from chipcompiler.engine.observers import ExecutionObserver

    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("routing", "ecc"),
            }
        ],
    }
    engine_flow: Any = EngineFlow(workspace)
    workspace_step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)

    monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
    monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)

    observer = ExecutionObserver(object())
    assert engine_flow.run_step(workspace_step, observer=observer) == StateEnum.Success


def test_engine_flow_default_steps_start_with_synthesis_then_the_floorplan(tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"

    engine_flow: Any = EngineFlow(workspace)
    engine_flow.build_default_steps()

    assert [(step["name"], step["tool"]) for step in workspace.flow.data["steps"][:4]] == [
        (StepEnum.SYNTHESIS.value, "yosys"),
        (StepEnum.PRE_FLOORPLAN.value, "ecc"),
        (StepEnum.MACRO_PLACEMENT.value, "dreamplace"),
        (StepEnum.POST_FLOORPLAN.value, "ecc"),
    ]


def test_engine_flow_persists_run_facts_before_refreshing_qor_analysis(
    monkeypatch,
    tmp_path,
):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.parameters.data["frequency_max"] = 500
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("routing", "ecc"),
            }
        ],
    }
    step_feature = tmp_path / "feature" / "routing.step.json"
    sdc_path = tmp_path / "gcd.sdc"
    sdc_contents = "create_clock -name clk -period 2 [get_ports clk]\n"
    sdc_path.write_text(sdc_contents, encoding="utf-8")
    workspace.pdk.sdc = sdc_path
    step_feature.parent.mkdir()
    step_feature.write_text(json.dumps({"routing": {"DR": []}}), encoding="utf-8")
    workspace_step = EccStep(
        name="routing",
        directory=tmp_path,
        tool="ecc",
        feature=EccFeature(step=step_feature),
    )
    engine_flow: Any = EngineFlow(workspace)
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)
    refreshed = []

    monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
    monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)
    monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)

    def refresh_metrics(*, workspace, step):
        refreshed.append(json.loads(step.feature.step.read_text(encoding="utf-8")))
        return StepMetrics(data={"Tool": step.tool})

    monkeypatch.setattr(tools, "build_step_metrics", refresh_metrics)

    assert engine_flow.run_step(workspace_step) == StateEnum.Success

    assert refreshed and refreshed[0]["routing"] == {"DR": []}
    run = refreshed[0]["run"]
    assert run["state"] == StateEnum.Success.value
    assert run["runtime_seconds"] >= 0
    assert run["peak_memory_mb"] >= 0
    assert refreshed[0]["constraints"] == {
        "sdc": {
            "availability": "available",
            "sha256": sha256(sdc_contents.encode("utf-8")).hexdigest(),
            "size_bytes": len(sdc_contents.encode("utf-8")),
            "target_frequency_mhz": 500.0,
        }
    }


def test_engine_flow_does_not_delay_short_step_before_return(monkeypatch, tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("routing", "ecc"),
            }
        ],
    }
    engine_flow: Any = EngineFlow(workspace)
    workspace_step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)
    sleep_calls = []

    monkeypatch.setattr(tools, "run_step", lambda **_kwargs: False)
    monkeypatch.setattr(flow_module.time, "sleep", sleep_calls.append)

    assert engine_flow.run_step(workspace_step) is StateEnum.Imcomplete
    assert sleep_calls == []


_SYNTHESIS_LEC = "lec@synthesis"


def test_failed_synthesis_lec_is_persisted_as_incomplete(monkeypatch, tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": _SYNTHESIS_LEC,
                "tool": "kepler_formal",
                "state": "Unstart",
                **step_fields(_SYNTHESIS_LEC, "kepler_formal"),
            }
        ],
    }
    workspace.flow.path.write_text(json.dumps(workspace.flow.data), encoding="utf-8")
    workspace_step = EccStep(name=_SYNTHESIS_LEC, directory=tmp_path, tool="kepler_formal")
    engine_flow: Any = EngineFlow(workspace)
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)

    monkeypatch.setattr(
        flow_module,
        "execute_tool_step",
        lambda *args, **kwargs: SimpleNamespace(
            error=None, elapsed_seconds=0.1, peak_memory_mb=1.0, runtime="0:00:00"
        ),
    )
    monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: False)

    assert engine_flow.run_step(workspace_step) is StateEnum.Imcomplete
    assert workspace.flow.data["steps"][0]["state"] == StateEnum.Imcomplete.value


def test_step_execution_exception_is_persisted_as_incomplete(monkeypatch, tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("routing", "ecc"),
            }
        ],
    }
    workspace.flow.path.write_text(json.dumps(workspace.flow.data), encoding="utf-8")
    workspace_step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    engine_flow: Any = EngineFlow(workspace)
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)

    monkeypatch.setattr(
        flow_module,
        "execute_tool_step",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("worker crashed")),
    )

    assert engine_flow.run_step(workspace_step) is StateEnum.Imcomplete
    assert workspace.flow.data["steps"][0]["state"] == StateEnum.Imcomplete.value


def test_run_steps_stops_after_synthesis_lec_failure(monkeypatch, tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": _SYNTHESIS_LEC,
                "tool": "kepler_formal",
                "state": "Unstart",
                **step_fields(_SYNTHESIS_LEC, "kepler_formal"),
            },
            {
                "name": StepEnum.FLOORPLAN.value,
                "tool": "ecc",
                "state": "Unstart",
                **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
            },
        ],
    }
    engine_flow: Any = EngineFlow(workspace)
    engine_flow.workspace_steps = [
        EccStep(name=_SYNTHESIS_LEC, directory=tmp_path, tool="kepler_formal"),
        EccStep(name=StepEnum.FLOORPLAN.value, directory=tmp_path, tool="ecc"),
    ]
    calls = []

    def fake_run_step(step, **_kwargs):
        calls.append(step.name)
        if step.name == _SYNTHESIS_LEC:
            return StateEnum.Imcomplete
        return StateEnum.Success

    monkeypatch.setattr(engine_flow, "run_step", fake_run_step)
    monkeypatch.setattr(flow_module, "log_flow", lambda **_kwargs: None)

    assert engine_flow.run_steps() is False
    assert calls == [_SYNTHESIS_LEC]


def test_checker_batch_honors_the_info_category_fallback(monkeypatch, tmp_path):
    import chipcompiler.tools as tools_api
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd")
    )
    inputs = []
    outputs = {
        "routing": EccOutput(def_=tmp_path / "routing.def", verilog=tmp_path / "routing.v"),
        "filler": EccOutput(def_=tmp_path / "filler.def", verilog=tmp_path / "filler.v"),
    }

    def fake_create_step(workspace, step, eda, **kwargs):
        inputs.append((step, kwargs["input_def"]))
        return EccStep(name=step, tool=eda, output=outputs.get(step, EccOutput()))

    monkeypatch.setattr(tools_api, "create_step", fake_create_step)
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                **step_fields("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                **step_fields("filler", "ecc"),
            },
            {
                "name": "drc",
                "tool": "ecc",
                "info": {"category": "CHECKER"},
                **step_fields("drc", "ecc"),
            },
            {
                "name": "lvs",
                "tool": "ecc",
                "info": {"category": "CHECKER"},
                **step_fields("lvs", "ecc"),
            },
        ],
    }

    flow.create_step_workspaces()

    assert inputs[2:] == [
        ("drc", outputs["filler"].def_),
        ("lvs", outputs["filler"].def_),
    ]


def test_checklist_gate_follows_the_input_chain(tmp_path):
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd")
    )
    flow_path = tmp_path / "home" / "flow.json"
    flow_path.parent.mkdir()
    workspace.flow.path = flow_path
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                "checklist": {"status": "blocked"},
                **step_directory("filler", "ecc"),
            },
            {
                "name": "lvs",
                "tool": "ecc",
                "category": "CHECKER",
                **step_directory("lvs", "ecc"),
            },
            {
                "name": "drc",
                "tool": "ecc",
                "category": "CHECKER",
                **step_directory("drc", "ecc"),
            },
            {
                "name": "antenna_check",
                "tool": "ecc",
                "category": "CHECKER",
                **step_directory("antenna_check", "ecc"),
            },
            {
                "name": "harden",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("harden", "ecc"),
            },
        ],
    }

    for checker in ("lvs", "drc", "antenna_check"):
        assert flow._blocked_checklist_prerequisite(EccStep(name=checker, tool="ecc")) is None

    assert flow._blocked_checklist_prerequisite(EccStep(name="harden", tool="ecc")) == "filler"


def test_checklist_gate_blocks_the_step_after_a_synced_blocked_prerequisite(tmp_path, monkeypatch):
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd")
    )
    flow_path = tmp_path / "home" / "flow.json"
    flow_path.parent.mkdir()
    workspace.flow.path = flow_path
    flow: Any = EngineFlow(workspace)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                "state": "Success",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                "state": "Unstart",
                "checklist": [{"id": "filler.preexisting", "state": "pass"}],
                **step_directory("filler", "ecc"),
            },
        ],
    }
    checklist_path = tmp_path / "route_checklist.json"
    checklist_path.write_text(
        json.dumps({"status": "blocked", "checklist": [{"id": "routing", "blocked": True}]}),
        encoding="utf-8",
    )
    sync_step_checklist(
        flow,
        EccStep(
            name="routing",
            tool="ecc",
            directory=tmp_path,
            checklist=ChecklistState(path=checklist_path),
        ),
    )
    monkeypatch.setattr(
        flow_module,
        "execute_tool_step",
        lambda **_kwargs: pytest.fail("blocked step must not run its tool"),
    )

    completed = []
    observer = SimpleNamespace(
        on_step_completed=lambda step, state, error: completed.append((step.name, state, error))
    )

    assert flow.run_step(EccStep(name="filler", tool="ecc"), observer=observer) is (
        StateEnum.Invalid
    )

    # The run reports the blocked step like a step that failed.
    assert completed == [("filler", StateEnum.Invalid, "routing")]
    entry = flow.get_step("filler", "ecc")
    assert entry == {
        "name": "filler",
        "tool": "ecc",
        "category": "PNR",
        "state": "Unstart",
        "directory": "filler_ecc",
        "checklist_status": {
            "status": "blocked",
            "blocked": True,
            "failed_items": ["prerequisite:routing"],
            "source": "home/flow.json",
        },
        # Why the step did not run, reported like the failure of a step.
        "failure": {
            "kind": "gate_blocked",
            "summary": "blocked by the checklist of routing: routing",
            "message": "blocked by the checklist of routing: routing",
            "code": "checklist.prerequisite_blocked",
            "confidence": "confirmed",
            "cause_step": "routing",
            "recovery_start_step": "routing",
            "blocked_steps": ["filler"],
            "affected_steps": ["filler"],
            "actions": [
                {
                    "id": "inspect_checklist",
                    "tier": "guided",
                    "label_key": "diagnostic.action.inspect_checklist",
                    "label_fallback": "Inspect the checklist",
                    "cli_command": "ecc report checklist",
                }
            ],
            "hint": "The checklist of routing blocks the steps after it; ecc report checklist "
            "shows why. Fix the cause and run the flow again.",
        },
    }
    assert "checklist" not in entry
    assert all(not isinstance(step.get("checklist"), dict) for step in workspace.flow.data["steps"])


@pytest.mark.parametrize("status", ["passed", "attention", "unknown", None])
def test_run_step_runs_after_a_non_blocked_prerequisite(tmp_path, monkeypatch, status):
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    flow_path = tmp_path / "home" / "flow.json"
    flow_path.parent.mkdir()
    workspace.flow.path = flow_path
    flow: Any = EngineFlow(workspace)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                "state": "Success",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                "state": "Unstart",
                **step_directory("filler", "ecc"),
            },
        ],
    }
    if status is not None:
        route = flow.get_step("routing", "ecc")
        assert route is not None
        route["checklist_status"] = {"status": status, "blocked": False}
        flow.save()
    step = EccStep(name="filler", directory=tmp_path, tool="ecc")
    flow.workspace_steps = [step]
    monkeypatch.setattr(flow, "engine_db", SimpleNamespace(engine=None))
    called = []
    monkeypatch.setattr(tools, "run_step", lambda **kwargs: called.append(kwargs["step"]) or True)
    monkeypatch.setattr(flow, "check_step_result", lambda **_kwargs: True)
    monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)

    assert flow.run_step(step) == StateEnum.Success
    assert called == [step]


@pytest.mark.parametrize("status", ["passed", "attention", "unknown", None])
def test_checklist_gate_allows_non_blocked_status(tmp_path, status):
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    flow_path = tmp_path / "home" / "flow.json"
    flow_path.parent.mkdir()
    workspace.flow.path = flow_path
    flow: Any = EngineFlow(workspace)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("filler", "ecc"),
            },
        ],
    }
    if status is not None:
        route = flow.get_step("routing", "ecc")
        assert route is not None
        route["checklist_status"] = {"status": status, "blocked": False}
        flow.save()

    assert flow._blocked_checklist_prerequisite(EccStep(name="filler", tool="ecc")) is None


def test_unregistered_checker_step_fails_the_classification(tmp_path):
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "custom",
                "tool": "one",
                "category": "CHECKER",
                **step_directory("custom", "one"),
            }
        ],
    }

    with pytest.raises(ValueError, match="no flow policy registered"):
        flow._is_checker_step(EccStep(name="custom", tool="one"))
