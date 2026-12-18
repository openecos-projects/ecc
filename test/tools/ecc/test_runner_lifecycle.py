"""Lifecycle teardown and save_data failure handling in ECC runners and module."""

import json
from typing import cast

import pytest

from chipcompiler.data import PDK, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.data.parameter import Parameters
from chipcompiler.tools.ecc import gds_merge, rcx, signoff
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.eccdb_module import EccModule
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import json_read


def _subflow_states(subflow_path) -> dict[str, str]:
    data = json_read(subflow_path)
    return {item["name"]: item["state"] for item in data["steps"]}


class _SubFlow:
    def __init__(self, **_kwargs):
        self.updates: list[dict] = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)


def test_module_run_routing_destroys_rt_on_exception_and_skips_on_init_false():
    events: list[str] = []

    class _FakeNative:
        def __init__(self, *, init_result=True, raise_on_run=False):
            self._init_result = init_result
            self._raise_on_run = raise_on_run

        def init_rt(self, config):
            events.append(f"init:{config}")
            return self._init_result

        def run_rt(self):
            events.append("run")
            if self._raise_on_run:
                raise RuntimeError("rt crash")
            return True

        def destroy_rt(self):
            events.append("destroy")

    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = _FakeNative(raise_on_run=True)
    with pytest.raises(RuntimeError, match="rt crash"):
        module.run_routing("/cfg/route.json")
    assert events == ["init:/cfg/route.json", "run", "destroy"]

    events.clear()
    module.ecc = _FakeNative(init_result=False)
    assert module.run_routing("/cfg/route.json") is False
    assert events == ["init:/cfg/route.json"]


@pytest.mark.parametrize(
    ("runner_fn", "step_name", "init_attr", "run_attr", "destroy_attr"),
    [
        (ecc_runner.run_drc, StepEnum.DRC.value, "init_drc", "run_drc", "destroy_drc"),
        (ecc_runner.run_lvs, StepEnum.LVS.value, "init_lvs", "run_lvs", "destroy_lvs"),
        (ecc_runner.run_filler, StepEnum.FILLER.value, "init_mj", "run_filler", "destroy_mj"),
        (
            ecc_runner.run_pre_floorplan,
            StepEnum.PRE_FLOORPLAN.value,
            "init_fp",
            "run_simple_fp",
            "destroy_fp",
        ),
        (
            ecc_runner.run_post_floorplan,
            StepEnum.POST_FLOORPLAN.value,
            "init_fp",
            "run_fp",
            "destroy_fp",
        ),
    ],
)
def test_runner_always_calls_destroy_when_native_run_raises(
    tmp_path, monkeypatch, runner_fn, step_name, init_attr, run_attr, destroy_attr
):
    destroyed: list[str] = []
    fp_cfg = tmp_path / "floorplan.json"
    fp_cfg.write_text(json.dumps({"macro_placer": {"mode": "file", "file_path": ""}}))
    verilog = tmp_path / "netlist.v"
    verilog.write_text("module top; endmodule\n")

    class _Module:
        def read_lvs_verilog(self, *_args, **_kwargs):
            return True

        def set_net(self, **_kwargs):
            pass

    setattr(_Module, init_attr, lambda self, **_kw: True)
    setattr(_Module, run_attr, lambda self, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    setattr(_Module, destroy_attr, lambda self: destroyed.append(destroy_attr))

    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"clock": "clk"}),
        config={StepEnum.FLOORPLAN.value: fp_cfg, "macro_location": tmp_path / "macro.tcl"},
    )
    step = EccStep(name=step_name)
    if step_name == StepEnum.DRC.value:
        step.data.steps = {step_name: tmp_path}
    step.input.verilog = verilog
    monkeypatch.setattr(ecc_runner, "EccSubFlow", _SubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())
    monkeypatch.setattr(ecc_runner, "wipe_stale_lvs_outputs", lambda _step: None)

    with pytest.raises(RuntimeError, match="boom"):
        runner_fn(workspace=workspace, step=step)

    assert destroyed == [destroy_attr]


def test_save_data_false_marks_incomplete_and_skips_analysis_across_runners(tmp_path, monkeypatch):
    analyzed: list[str] = []
    fp_cfg = tmp_path / "floorplan.json"
    fp_cfg.write_text(json.dumps({"macro_placer": {"file_path": ""}}))
    sdc = tmp_path / "design.sdc"
    sdc.write_text("create_clock -period 10 [get_ports clk]\n")
    db_feat = tmp_path / "db.json"
    db_feat.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
    spef = tmp_path / "design.spef"
    spef.write_text("*SPEF\n")
    lib = tmp_path / "std.lib"
    lib.write_text("library(std){}\n")
    sta_cfg = tmp_path / "sta.json"
    sta_cfg.write_text("{}")

    class _Module:
        def update_sta_data_config(self, **_kw):
            pass

        def run_cts(self, **_kw):
            return True

        def report_cts(self, **_kw):
            pass

        def feature_cts_map(self, **_kw):
            pass

        def feature_cts_timing(self):
            return {}

        def run_routing(self, **_kw):
            return True

        def init_mj(self, **_kw):
            return True

        def run_filler(self, **_kw):
            return True

        def destroy_mj(self):
            pass

        def gds_save(self, **_kw):
            return True

        def set_net(self, **_kw):
            pass

        def init_fp(self, **_kw):
            return True

        def run_simple_fp(self):
            return True

        def run_fp(self):
            return True

        def destroy_fp(self):
            pass

        def feature_sammry(self, **_kw):
            return True

    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(name="ics55", libs=[lib], sdc=sdc, mapping_file=None),
        parameters=Parameters(data={"clock": "clk"}),
        config={
            StepEnum.FLOORPLAN.value: fp_cfg,
            "macro_location": tmp_path / "macro.tcl",
            "sta": sta_cfg,
        },
    )
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kw: False)
    monkeypatch.setattr(ecc_runner, "save_cts_timing_feature_facts", lambda *_a: True)
    monkeypatch.setattr(gds_merge, "merge_pdk_cell_layouts", lambda *_a: True)
    monkeypatch.setattr(ecc_runner, "clock_tree_stage_for_step", lambda *_a: None)
    monkeypatch.setattr(ecc_runner, "step_tcl_path", lambda *_a, **_kw: sdc)
    monkeypatch.setattr(signoff, "step_tcl_path", lambda *_a, **_kw: sdc)
    monkeypatch.setattr(
        ecc_runner,
        "run_analysis",
        lambda **kw: analyzed.append(kw["step"].name),
    )

    for runner_fn, step_name in (
        (ecc_runner.run_cts, StepEnum.CTS.value),
        (ecc_runner.run_routing, StepEnum.ROUTING.value),
        (ecc_runner.run_filler, StepEnum.FILLER.value),
        (ecc_runner.run_pre_floorplan, StepEnum.PRE_FLOORPLAN.value),
        (ecc_runner.run_post_floorplan, StepEnum.POST_FLOORPLAN.value),
    ):
        subflow = _SubFlow()
        monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda subflow=subflow, **_kw: subflow)
        assert runner_fn(workspace=workspace, step=EccStep(name=step_name)) is False
        assert subflow.updates[-1] == {"step_name": "save data", "state": StateEnum.Imcomplete}

    # run_prepared_sta also marks save_data incomplete and skips run_analysis on save_data=False.
    sta_subflow = _SubFlow()
    monkeypatch.setattr(signoff, "EccSubFlow", lambda **_kw: sta_subflow)
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **_kw: sta_subflow)
    monkeypatch.setattr(
        signoff,
        "collect_sta_signoff_items",
        lambda *_a: [
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(lib)],
                "spef_file": str(spef),
            }
        ],
    )
    sta_step = EccStep(name=StepEnum.STA.value)
    sta_step.feature.db = db_feat
    sta_step.report.dir = tmp_path / "sta_report"
    sta_step.feature.dir = tmp_path / "sta_feature"
    assert (
        signoff.run_prepared_sta(
            workspace, sta_step, cast(EccModule, _Module()), lambda *_a, **_kw: None
        )
        is False
    )
    assert sta_subflow.updates[-1] == {"step_name": "save data", "state": StateEnum.Imcomplete}
    assert analyzed == []


def test_run_filler_fails_closed_when_gds_save_returns_false(tmp_path, monkeypatch):
    merged: list[str] = []
    subflow = _SubFlow()

    class _Module:
        def init_mj(self, **_kw):
            return True

        def run_filler(self, **_kw):
            return True

        def destroy_mj(self):
            pass

        def gds_save(self, **_kw):
            return False

    workspace = Workspace(directory=tmp_path)
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **_kw: subflow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())
    monkeypatch.setattr(ecc_runner, "clock_tree_stage_for_step", lambda *_a: None)
    monkeypatch.setattr(
        gds_merge, "merge_pdk_cell_layouts", lambda *_a: merged.append("merged") or True
    )
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kw: merged.append("saved") or True)

    assert (
        ecc_runner.run_filler(workspace=workspace, step=EccStep(name=StepEnum.FILLER.value))
        is False
    )
    assert merged == []
    assert subflow.updates[-1] == {"step_name": "save data", "state": StateEnum.Imcomplete}


def test_real_module_init_drc_false_aborts_before_run_and_destroy(tmp_path, monkeypatch):
    calls: list[str] = []

    class _FakeNative:
        def init_drc(self, **_kw):
            calls.append("init_drc")
            return False

        def run_drc(self):
            calls.append("run_drc")
            return True

        def destroy_drc(self):
            calls.append("destroy_drc")
            return True

    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = _FakeNative()
    subflow_path = tmp_path / "drc" / "subflow.json"
    subflow_path.parent.mkdir()
    step = EccStep(name=StepEnum.DRC.value)
    step.data.steps = {step.name: subflow_path.parent}
    step.subflow.path = subflow_path
    workspace = Workspace(directory=tmp_path)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: module)

    assert ecc_runner.run_drc(workspace=workspace, step=step) is False
    assert calls == ["init_drc"]
    assert _subflow_states(subflow_path)[EccSubFlowEnum.run_DRC.value] == StateEnum.Imcomplete.value


@pytest.mark.parametrize(
    ("init_result", "run_result", "expect_destroy"), [(False, True, False), (True, False, True)]
)
def test_post_floorplan_explicit_false_marks_stage_incomplete_in_subflow_json(
    tmp_path, monkeypatch, init_result, run_result, expect_destroy
):
    destroyed: list[str] = []
    fp_cfg = tmp_path / "floorplan.json"
    fp_cfg.write_text(json.dumps({"macro_placer": {"file_path": ""}}))

    class _Module:
        def init_fp(self, **_kw):
            return init_result

        def run_fp(self):
            return run_result

        def destroy_fp(self):
            destroyed.append("destroy_fp")

    subflow_path = tmp_path / "post_fp" / "subflow.json"
    subflow_path.parent.mkdir()
    step = EccStep(name=StepEnum.POST_FLOORPLAN.value)
    step.subflow.path = subflow_path
    workspace = Workspace(
        directory=tmp_path,
        config={StepEnum.FLOORPLAN.value: fp_cfg, "macro_location": tmp_path / "macro.tcl"},
    )
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())

    assert ecc_runner.run_post_floorplan(workspace=workspace, step=step) is False
    assert destroyed == (["destroy_fp"] if expect_destroy else [])
    states = _subflow_states(subflow_path)
    assert states[EccSubFlowEnum.load_data.value] == StateEnum.Success.value
    assert states[EccSubFlowEnum.create_tracks.value] == StateEnum.Imcomplete.value


def test_sta_and_rcx_persist_save_data_incomplete_even_on_legacy_subflow_reopen(
    tmp_path, monkeypatch
):
    # Pre-seed legacy two-stage subflow.json files (missing save data / analysis)
    # to prove EccSubFlow reconciles stage lists on reopen and persists save_data=Incomplete.
    sdc = tmp_path / "design.sdc"
    sdc.write_text("create_clock -period 10 [get_ports clk]\n")
    db_feat = tmp_path / "db.json"
    db_feat.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
    spef = tmp_path / "design.spef"
    spef.write_text("*SPEF\n")
    lib = tmp_path / "std.lib"
    lib.write_text("library(std){}\n")
    sta_cfg = tmp_path / "sta.json"
    sta_cfg.write_text("{}")

    class _Module:
        def feature_sammry(self, **_kw):
            return True

        def init_rcx(self, **_kw):
            return True

        def run_rcx(self):
            return True

        def destroy_rcx(self):
            pass

    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(name="ics55", libs=[lib], sdc=sdc, mapping_file=None),
        config={"sta": sta_cfg, StepEnum.RCX.value: tmp_path / "rcx.json"},
    )
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kw: False)
    monkeypatch.setattr(ecc_runner, "step_tcl_path", lambda *_a, **_kw: sdc)
    monkeypatch.setattr(signoff, "step_tcl_path", lambda *_a, **_kw: sdc)
    monkeypatch.setattr(rcx, "copy_rcx_spef_outputs", lambda *_a: True)
    monkeypatch.setattr(rcx, "resolve_rcx_dirs", lambda *_a: (None, None))
    monkeypatch.setattr(
        signoff,
        "collect_sta_signoff_items",
        lambda *_a: [
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(lib)],
                "spef_file": str(spef),
            }
        ],
    )

    # Legacy STA subflow.json without save data
    sta_subflow = tmp_path / "sta" / "subflow.json"
    sta_subflow.parent.mkdir()
    sta_subflow.write_text(
        json.dumps(
            {
                "path": str(sta_subflow),
                "steps": [
                    {"name": "load data", "state": "Success"},
                    {"name": "run sta", "state": "Success"},
                ],
            }
        )
    )
    sta_step = EccStep(name=StepEnum.STA.value)
    sta_step.subflow.path = sta_subflow
    sta_step.feature.db = db_feat
    sta_step.report.dir = tmp_path / "sta_report"
    sta_step.feature.dir = tmp_path / "sta_feature"
    assert (
        signoff.run_prepared_sta(
            workspace, sta_step, cast(EccModule, _Module()), lambda *_a, **_kw: None
        )
        is False
    )
    sta_states = _subflow_states(sta_subflow)
    assert sta_states[EccSubFlowEnum.run_sta.value] == StateEnum.Success.value
    assert sta_states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value

    # Legacy RCX subflow.json without save data
    rcx_subflow = tmp_path / "rcx" / "subflow.json"
    rcx_subflow.parent.mkdir()
    rcx_subflow.write_text(
        json.dumps(
            {
                "path": str(rcx_subflow),
                "steps": [
                    {"name": "load data", "state": "Success"},
                    {"name": "run rcx", "state": "Success"},
                ],
            }
        )
    )
    rcx_step = EccStep(name=StepEnum.RCX.value)
    rcx_step.subflow.path = rcx_subflow
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())
    assert ecc_runner.run_rcx(workspace=workspace, step=rcx_step) is False
    rcx_states = _subflow_states(rcx_subflow)
    assert rcx_states[EccSubFlowEnum.run_rcx.value] == StateEnum.Success.value
    assert rcx_states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value

    # Legacy HARDEN subflow.json drops obsolete save data on reopen.
    harden_subflow = tmp_path / "harden" / "subflow.json"
    harden_subflow.parent.mkdir()
    harden_subflow.write_text(
        json.dumps(
            {
                "path": str(harden_subflow),
                "steps": [
                    {"name": "load data", "state": "Success"},
                    {"name": "run harden", "state": "Success"},
                    {"name": "save data", "state": "Unstart"},
                ],
            }
        )
    )
    harden_step = EccStep(name=StepEnum.HARDEN.value)
    harden_step.subflow.path = harden_subflow
    EccSubFlow(workspace=workspace, workspace_step=harden_step)
    assert list(_subflow_states(harden_subflow)) == ["load data", "run harden"]

    # Reset-before-first-run empty {"steps": []} subflow.json reconciles declared stages too.
    for step_enum, expected_run in (
        (StepEnum.STA, EccSubFlowEnum.run_sta.value),
        (StepEnum.RCX, EccSubFlowEnum.run_rcx.value),
    ):
        reset_subflow = tmp_path / f"reset_{step_enum.value}" / "subflow.json"
        reset_subflow.parent.mkdir()
        reset_subflow.write_text(json.dumps({"path": str(reset_subflow), "steps": []}))
        reset_step = EccStep(name=step_enum.value)
        reset_step.subflow.path = reset_subflow
        if step_enum is StepEnum.STA:
            reset_step.feature.db = db_feat
            reset_step.report.dir = tmp_path / "reset_sta_report"
            reset_step.feature.dir = tmp_path / "reset_sta_feature"
            assert (
                signoff.run_prepared_sta(
                    workspace, reset_step, cast(EccModule, _Module()), lambda *_a, **_kw: None
                )
                is False
            )
        else:
            assert ecc_runner.run_rcx(workspace=workspace, step=reset_step) is False
        states = _subflow_states(reset_subflow)
        assert states[expected_run] == StateEnum.Success.value
        assert states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value


def test_run_cts_marks_save_data_incomplete_when_timing_facts_fail(tmp_path, monkeypatch):
    analyzed: list[str] = []

    class _Module:
        def update_sta_data_config(self, **_kw):
            pass

        def run_cts(self, **_kw):
            return True

        def report_cts(self, **_kw):
            pass

        def feature_cts_map(self, **_kw):
            pass

        def feature_cts_timing(self):
            return {}

    subflow_path = tmp_path / "cts" / "subflow.json"
    subflow_path.parent.mkdir()
    step = EccStep(name=StepEnum.CTS.value)
    step.subflow.path = subflow_path
    workspace = Workspace(directory=tmp_path)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kw: _Module())
    monkeypatch.setattr(ecc_runner, "step_tcl_path", lambda *_a, **_kw: "")
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kw: True)
    monkeypatch.setattr(ecc_runner, "save_cts_timing_feature_facts", lambda *_a: False)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kw: analyzed.append(kw["step"].name))

    assert ecc_runner.run_cts(workspace=workspace, step=step) is False
    states = _subflow_states(subflow_path)
    assert states[EccSubFlowEnum.run_CTS.value] == StateEnum.Success.value
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value
    assert analyzed == []
