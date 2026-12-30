import pytest

from chipcompiler.data import EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.data.parameter import Parameters
from chipcompiler.data.workspace.macro_location import render_macro_location_tcl
from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner


class FakeSubFlow:
    def __init__(self, **_kwargs):
        self.updates = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)


@pytest.mark.parametrize(
    ("backend", "analysis_enabled", "placement_only"),
    [("ecc", True, False), ("ecc", False, False), ("ecc", None, False), ("openroad", True, True)],
)
def test_terminal_placement_honors_analysis_setting(
    monkeypatch, tmp_path, backend, analysis_enabled, placement_only
):
    from chipcompiler.replay import capture

    calls = []
    subflow = FakeSubFlow()
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(
            data={} if analysis_enabled is None else {"run_analysis": analysis_enabled},
        ),
    )
    step = EccStep(name=StepEnum.PLACEMENT.value)

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            pass

        def run_placement(self):
            return True

    class FakeEccModule:
        def close(self):
            pass

        def feature_eval_map(self, path):
            assert path == step.feature.map
            calls.append("feature_placement_map")

    module = FakeEccModule()
    monkeypatch.setattr(dreamplace_runner, "_placement_backend", lambda *_args: backend)
    step.feature.map = tmp_path / "placement.json"
    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)
    monkeypatch.setattr(dreamplace_runner.ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    monkeypatch.setattr(dreamplace_runner.ecc_runner, "create_db_engine", lambda *_args: module)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **_kwargs: calls.append("save_data") or True,
    )
    monkeypatch.setattr(
        dreamplace_runner, "run_analysis", lambda **_kwargs: calls.append("analysis")
    )
    monkeypatch.setattr(capture, "capture_placement_result", lambda *_args: calls.append("capture"))

    assert dreamplace_runner.run_placement(workspace, step)
    placement = next(update for update in subflow.updates if update["step_name"] == "run placement")
    assert placement.get("info", {}).get("placement_only", False) is placement_only
    if placement_only:
        assert calls == ["capture"]
    elif analysis_enabled is False:
        # Even without analysis, ECCDB is the input for subsequent steps.
        assert calls == ["save_data"]
    else:
        assert calls == ["save_data", "feature_placement_map", "analysis"]


def test_macro_placement_step_runs_and_saves_outputs(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()

    class FakeDreamplaceModule:
        def __init__(self, **kwargs):
            assert kwargs["step"].name == StepEnum.MACRO_PLACEMENT.value
            calls.append("init")

        def run_macro_placement(self):
            calls.append("run")
            return True

    class FakeEccModule:
        def tcl_save(self, output_path):
            calls.append(("tcl_save", output_path))
            return True

    macro_location = tmp_path / "macro_location.tcl"
    module = FakeEccModule()
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: module,
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: calls.append(("save", kwargs["step"].name)) or True,
    )
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)

    assert (
        dreamplace_runner.run_macro_placement(
            Workspace(directory=tmp_path, config={"macro_location": macro_location}), step
        )
        is True
    )
    assert calls == [
        "init",
        "run",
        ("tcl_save", macro_location),
        ("save", StepEnum.MACRO_PLACEMENT.value),
    ]
    assert [update["step_name"] for update in subflow.updates] == [
        "load data",
        "macro placement",
        "save data",
    ]
    assert subflow.updates[1]["state"] is StateEnum.Success


def test_macro_placement_stops_when_tcl_handoff_fails(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            pass

        def run_macro_placement(self):
            calls.append("run")
            return True

    class FakeEccModule:
        def tcl_save(self, output_path):
            calls.append(("tcl_save", output_path))
            return False

    macro_location = tmp_path / "macro_location.tcl"
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: FakeEccModule(),
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **_kwargs: calls.append("save") or True,
    )
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)

    assert (
        dreamplace_runner.run_macro_placement(
            Workspace(directory=tmp_path, config={"macro_location": macro_location}), step
        )
        is False
    )
    assert calls == ["run", ("tcl_save", macro_location)]
    assert [update["step_name"] for update in subflow.updates] == ["load data", "macro placement"]
    assert subflow.updates[-1]["state"] is StateEnum.Imcomplete


def test_macro_placement_skips_dreamplace_when_manual_placements_set(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            calls.append("init")

        def run_macro_placement(self):
            calls.append("run")
            return True

    class FakeEccModule:
        def tcl_save(self, output_path):
            calls.append(("tcl_save", output_path))
            return True

    macro_location = tmp_path / "macro_location.tcl"
    module = FakeEccModule()
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)
    workspace = Workspace(
        directory=tmp_path,
        config={"macro_location": macro_location},
        parameters=Parameters(
            data={
                "macro": {
                    "placements": [{"instance": "u0", "x": 1.0, "y": 2.0, "orientation": "R0"}]
                }
            }
        ),
    )

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: module,
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: calls.append(("save", kwargs["step"].name)) or True,
    )
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)

    assert dreamplace_runner.run_macro_placement(workspace, step) is True
    assert calls == [("save", StepEnum.MACRO_PLACEMENT.value)]
    assert [update["step_name"] for update in subflow.updates] == [
        "load data",
        "macro placement",
        "save data",
    ]
    assert [update["state"] for update in subflow.updates] == [
        StateEnum.Success,
        StateEnum.Success,
        StateEnum.Success,
    ]


def _record_logger_errors(monkeypatch, workspace):
    errors = []

    def _error(msg, *args):
        errors.append(msg % args if args else msg)

    monkeypatch.setattr(workspace.logger, "error", _error)
    return errors


def test_manual_macro_placement_gate_requires_configured_tcl(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()
    placements = [{"instance": "u0", "x": 1.0, "y": 2.0, "orientation": "R0"}]
    macro_location = tmp_path / "macro_location.tcl"
    workspace = Workspace(
        directory=tmp_path,
        config={"macro_location": macro_location},
        parameters=Parameters(data={"macro": {"manual_placement": True, "placements": placements}}),
    )
    errors = _record_logger_errors(monkeypatch, workspace)
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)

    class FakeEccModule:
        pass

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: FakeEccModule(),
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: calls.append(("save", kwargs["step"].name)) or True,
    )

    assert dreamplace_runner.run_macro_placement(workspace, step) is False
    assert calls == []
    assert [update["step_name"] for update in subflow.updates] == [
        "load data",
        "macro placement",
    ]
    assert subflow.updates[-1]["state"] is StateEnum.Imcomplete
    assert any("Manual macro placement is required" in message for message in errors)


def test_manual_macro_placement_gate_requires_placements(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()
    macro_location = tmp_path / "macro_location.tcl"
    macro_location.write_text(render_macro_location_tcl([]))
    workspace = Workspace(
        directory=tmp_path,
        config={"macro_location": macro_location},
        parameters=Parameters(data={"macro": {"manual_placement": True}}),
    )
    errors = _record_logger_errors(monkeypatch, workspace)
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)

    class FakeEccModule:
        pass

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: FakeEccModule(),
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: calls.append(("save", kwargs["step"].name)) or True,
    )

    assert dreamplace_runner.run_macro_placement(workspace, step) is False
    assert calls == []
    assert subflow.updates[-1]["state"] is StateEnum.Imcomplete
    assert any("Manual macro placement is required" in message for message in errors)


def test_manual_macro_placement_gate_continues_with_configured_handoff(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()
    placements = [{"instance": "u0", "x": 1.0, "y": 2.0, "orientation": "R0"}]
    macro_location = tmp_path / "macro_location.tcl"
    macro_location.write_text(render_macro_location_tcl(placements))
    workspace = Workspace(
        directory=tmp_path,
        config={"macro_location": macro_location},
        parameters=Parameters(data={"macro": {"manual_placement": True, "placements": placements}}),
    )
    step = EccStep(name=StepEnum.MACRO_PLACEMENT.value)

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            calls.append("init")

    class FakeEccModule:
        pass

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: FakeEccModule(),
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: calls.append(("save", kwargs["step"].name)) or True,
    )
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)

    assert dreamplace_runner.run_macro_placement(workspace, step) is True
    assert calls == [("save", StepEnum.MACRO_PLACEMENT.value)]
    assert [update["state"] for update in subflow.updates] == [
        StateEnum.Success,
        StateEnum.Success,
        StateEnum.Success,
    ]


def test_run_step_dispatches_macro_placement(monkeypatch, tmp_path):
    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(dreamplace_runner, "run_macro_placement", lambda **_kwargs: True)

    assert (
        dreamplace_runner.run_step(
            Workspace(directory=tmp_path), EccStep(name=StepEnum.MACRO_PLACEMENT.value)
        )
        is True
    )


def test_diff_sizing_saves_committed_db_before_feature_placement_map(monkeypatch, tmp_path):
    calls = []
    subflow = FakeSubFlow()

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            calls.append("init")

        def run_diff_sizing(self):
            calls.append("run_diff_sizing")
            return True

    class FakeEccModule:
        def __init__(self, tag: str, *, routed_wires: int):
            self.tag = tag
            self.routed_wires = routed_wires

        def close(self):
            calls.append(("close", self.tag))

        def feature_eval_map(self, json_path):
            # Native EarlyRouter clears regular-net wire lists during map eval.
            self.routed_wires = 0
            calls.append(("feature_placement_map", self.tag, str(json_path)))

    initial_module = FakeEccModule("initial", routed_wires=42)
    step = EccStep(name=StepEnum.DIFF_SIZING.value)
    step.feature.map = tmp_path / "sizing.json"

    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kwargs: subflow)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "get_eda_instance",
        lambda **_kwargs: initial_module,
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "create_db_engine",
        lambda *_: pytest.fail("ECCDB placement must retain the live database"),
    )
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "save_data",
        lambda **kwargs: (
            calls.append(("save_data", kwargs["ecc_module"].tag, kwargs["ecc_module"].routed_wires))
            or True
        ),
    )
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)

    assert dreamplace_runner.run_diff_sizing(Workspace(directory=tmp_path), step) is True
    assert calls == [
        "init",
        "run_diff_sizing",
        ("save_data", "initial", 42),
        ("feature_placement_map", "initial", str(step.feature.map)),
    ]
    assert [update["step_name"] for update in subflow.updates] == [
        "load data",
        "run diff sizing",
        "save data",
    ]
    assert [update["state"] for update in subflow.updates] == [
        StateEnum.Success,
        StateEnum.Success,
        StateEnum.Success,
    ]


def test_macro_placement_and_legalization_mark_save_data_incomplete_when_save_fails(
    monkeypatch, tmp_path
):
    analyzed: list[str] = []

    class FakeDreamplaceModule:
        def __init__(self, **_kwargs):
            pass

        def run_macro_placement(self):
            return True

        def run_legalization(self):
            return True

    class FakeEccModule:
        def tcl_save(self, _path):
            return True

    monkeypatch.setattr(
        dreamplace_runner.ecc_runner, "get_eda_instance", lambda **_kw: FakeEccModule()
    )
    monkeypatch.setattr(dreamplace_runner.ecc_runner, "save_data", lambda **_kw: False)
    monkeypatch.setattr(dreamplace_runner, "DreamplaceModule", FakeDreamplaceModule)
    monkeypatch.setattr(
        dreamplace_runner, "run_analysis", lambda **kw: analyzed.append(kw["step"].name)
    )

    macro_subflow = FakeSubFlow()
    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kw: macro_subflow)
    assert (
        dreamplace_runner.run_macro_placement(
            Workspace(directory=tmp_path, config={"macro_location": tmp_path / "macro.tcl"}),
            EccStep(name=StepEnum.MACRO_PLACEMENT.value),
        )
        is False
    )
    assert macro_subflow.updates[-1] == {"step_name": "save data", "state": StateEnum.Imcomplete}

    legal_subflow = FakeSubFlow()
    monkeypatch.setattr(dreamplace_runner, "EccSubFlow", lambda **_kw: legal_subflow)
    assert (
        dreamplace_runner.run_legalization(
            Workspace(directory=tmp_path), EccStep(name=StepEnum.LEGALIZATION.value)
        )
        is False
    )
    assert legal_subflow.updates[-1] == {"step_name": "save data", "state": StateEnum.Imcomplete}
    assert analyzed == []
