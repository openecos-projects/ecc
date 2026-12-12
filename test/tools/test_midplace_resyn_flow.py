import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import StepEnum, StepInput
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.tools.ecc_dreamplace import runner as dp_runner
from chipcompiler.tools.ecc_dreamplace.run_modes import DreamplaceRunMode, force_mode_config
from chipcompiler.tools.ecc_sizer import builder as sizer_builder


def test_midplace_and_preplace_schemas_registered():
    preplace_mode = lookup_schema("preplace.mode")
    assert preplace_mode is not None
    assert preplace_mode.default == "remove_buffers"
    assert set(preplace_mode.choices or ()) == {"preplace", "remove_buffers"}

    enable = lookup_schema("place.midplace_resyn_enable")
    stop_ovf = lookup_schema("place.midplace_coarse_stop_overflow")
    force = lookup_schema("place.midplace_resyn_force")
    max_util = lookup_schema("place.midplace_resyn_max_utilization")
    max_util_delta = lookup_schema("place.midplace_resyn_max_util_delta")
    area_weight = lookup_schema("place.midplace_resyn_area_weight")
    assert enable is not None and enable.default is True
    assert stop_ovf is not None and stop_ovf.default == pytest.approx(0.1)
    assert force is not None and force.default is False
    assert max_util is not None and max_util.default == pytest.approx(0.95)
    assert max_util_delta is not None and max_util_delta.default == pytest.approx(0.12)
    assert area_weight is not None and area_weight.default == pytest.approx(1.5)


def test_coarse_gp_run_mode_forces_pure_wl_unlegalized_settings():
    forced = force_mode_config(
        {
            "timing_opt_enabled": 1,
            "diff_timing_driven_placement": 1,
            "legalize_flag": 1,
            "detailed_place_flag": 1,
            "routability_opt_flag": 1,
            "repair_buffering_midplace_enable": True,
        },
        DreamplaceRunMode.COARSE_GP,
    )
    assert forced["coarse_gp_only_flag"] == 1
    assert forced["global_place_flag"] == 1
    assert forced["legalize_flag"] == 0
    assert forced["detailed_place_flag"] == 0
    assert forced["timing_opt_enabled"] == 0
    assert forced["diff_timing_driven_placement"] == 0
    assert forced["routability_opt_flag"] == 0
    assert forced["repair_buffering_midplace_enable"] is False


def _fake_workspace_and_step(
    tmp_path: Path, *, sizer_cfg: dict, step_name: str
) -> tuple[Any, Any, Path, Path]:
    sizer_cfg_path = tmp_path / "sizer_ecc.json"
    sizer_cfg_path.write_text(json.dumps(sizer_cfg), encoding="utf-8")
    lef = tmp_path / "tech.lef"
    lib = tmp_path / "cells.lib"
    sdc = tmp_path / "design.sdc"
    in_def = tmp_path / "in.def"
    in_v = tmp_path / "in.v"
    for p in (lef, lib, sdc, in_def, in_v):
        p.write_text("", encoding="utf-8")

    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    workspace = SimpleNamespace(
        design=SimpleNamespace(name="top_blk", top_module="top_blk"),
        config={"sizer": str(sizer_cfg_path)},
        pdk=SimpleNamespace(
            tech=str(lef),
            lefs=[str(lef)],
            libs=[str(lib)],
            bottom_layer="MET2",
            top_layer="MET5",
        ),
        directory=str(tmp_path),
    )
    step = SimpleNamespace(
        name=step_name,
        directory=str(tmp_path / "step_dir"),
        input=StepInput(def_=in_def, verilog=in_v, db=None),
        output=SimpleNamespace(
            def_=str(tmp_path / "out.def"),
            verilog=str(tmp_path / "out.v"),
        ),
        data=SimpleNamespace(workdir_for=lambda _name: str(workdir)),
        script=SimpleNamespace(
            timing_tcl=str(sdc),
            sdc=str(sdc),
        ),
        log=SimpleNamespace(file=str(tmp_path / "step.log")),
    )
    return workspace, step, workdir, sdc


def test_preplace_mode_switch_emits_remove_buffers_or_preplace(tmp_path, monkeypatch):
    ws, step, _, sdc = _fake_workspace_and_step(
        tmp_path, sizer_cfg={"preplace_mode": "remove_buffers"}, step_name=StepEnum.PREPLACE.value
    )
    monkeypatch.setattr(sizer_builder, "step_tcl_path", lambda _ws, _step: str(sdc))
    cmd_remove = sizer_builder._cmd_text(ws, step)
    assert "-remove_buffers" in cmd_remove
    assert "-preplace" not in cmd_remove

    Path(ws.config["sizer"]).write_text(json.dumps({"preplace_mode": "preplace"}), encoding="utf-8")
    cmd_default = sizer_builder._cmd_text(ws, step)
    assert "-preplace" in cmd_default
    assert "-remove_buffers" not in cmd_default


def test_build_midplace_sizer_scripts_emits_expected_flags(tmp_path, monkeypatch):
    ws, step, workdir, sdc = _fake_workspace_and_step(
        tmp_path,
        sizer_cfg={"vt_suffixes": ["H7H", "H7R", "H7L"]},
        step_name=StepEnum.PLACEMENT.value,
    )
    monkeypatch.setattr(sizer_builder, "step_tcl_path", lambda _ws, _step: str(sdc))
    out_def = workdir / "02_midplace.def"
    out_v = workdir / "02_midplace.v"

    env_path, cmd_path = sizer_builder.build_midplace_sizer_scripts(
        ws,
        step,
        workdir=workdir / "midplace",
        input_def=Path(step.input.def_),
        input_verilog=Path(step.input.verilog),
        output_def=out_def,
        output_verilog=out_v,
        resyn_enable=True,
        resyn_force=True,
        resyn_max_util=0.84,
        resyn_max_util_delta=0.10,
        resyn_area_weight=2.0,
    )
    assert env_path.is_file()
    assert cmd_path.is_file()
    cmd_text = cmd_path.read_text(encoding="utf-8")
    assert "-midplace" in cmd_text
    assert "-use_gr_rc 0" in cmd_text
    assert "-resyn_enable 1" in cmd_text
    assert "-resyn_force 1" in cmd_text
    assert "-resyn_max_util 0.84" in cmd_text
    assert "-resyn_max_util_delta 0.1" in cmd_text
    assert "-resyn_area_weight 2.0" in cmd_text
    assert str(out_def.resolve()) in cmd_text
    assert str(out_v.resolve()) in cmd_text


@dataclass
class _DummyStep:
    name: str
    directory: str
    input: StepInput
    output: SimpleNamespace
    data: SimpleNamespace
    feature: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(map=""))


def test_run_placement_orchestrates_three_phases_when_midplace_enabled(tmp_path, monkeypatch):
    dp_cfg = tmp_path / "dreamplace_ecc.json"
    dp_cfg.write_text(
        json.dumps(
            {
                "place_io_engine": "ecc",
                "midplace_resyn_enable": True,
                "midplace_coarse_stop_overflow": 0.28,
                "midplace_resyn_force": False,
                "midplace_resyn_max_utilization": 0.85,
            }
        ),
        encoding="utf-8",
    )
    step_dir = tmp_path / "05_placement"
    workdir = step_dir / "data"
    workdir.mkdir(parents=True)
    step = _DummyStep(
        name=StepEnum.PLACEMENT.value,
        directory=str(step_dir),
        input=StepInput(def_=tmp_path / "in.def", verilog=tmp_path / "in.v", db=None),
        output=SimpleNamespace(def_=str(tmp_path / "final.def"), verilog=str(tmp_path / "final.v")),
        data=SimpleNamespace(workdir_for=lambda _name: str(workdir)),
    )
    workspace = SimpleNamespace(
        directory=str(tmp_path),
        config={"dreamplace": str(dp_cfg)},
        parameters=SimpleNamespace(data={}),
    )

    events: list[tuple] = []

    class _FakeSubFlow:
        def __init__(self, **_kwargs):
            pass

        def update_step(self, step_name, state, info=None):
            events.append(("subflow", step_name, state.value))

    class _FakeEccModule:
        def __init__(self, tag):
            self.tag = tag

        def close(self):
            events.append(("close_db", self.tag))

        def feature_placement_map(self, **_kwargs):
            events.append(("feature_map", self.tag))

    class _FakeDreamplaceModule:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run_coarse_gp(self, *, stop_overflow=None):
            events.append(
                (
                    "coarse_gp",
                    Path(self.kwargs["input_def"]).name,
                    Path(self.kwargs["output_def"]).name,
                    stop_overflow,
                )
            )
            return True

        def run_placement(self):
            events.append(
                (
                    "final_placement",
                    Path(self.kwargs["input_def"]).name,
                    Path(self.kwargs["output_def"]).name,
                    self.kwargs["ecc_module"].tag,
                )
            )
            return True

    def _fake_midplace_sizer(_ws, _step, **kwargs):
        events.append(
            (
                "midplace_sizer",
                Path(kwargs["input_def"]).name,
                Path(kwargs["output_def"]).name,
                kwargs["resyn_enable"],
                kwargs["resyn_force"],
                kwargs["resyn_max_util"],
            )
        )
        return True

    monkeypatch.setattr(dp_runner, "EccSubFlow", _FakeSubFlow)
    monkeypatch.setattr(dp_runner, "DreamplaceModule", _FakeDreamplaceModule)
    monkeypatch.setattr(dp_runner, "effective_config_path", lambda _ws, _step: dp_cfg)
    monkeypatch.setattr(dp_runner, "_is_final_placement", lambda _step: True)
    monkeypatch.setattr(
        dp_runner.ecc_runner, "get_eda_instance", lambda **_kw: _FakeEccModule("initial_db")
    )
    monkeypatch.setattr(
        dp_runner.ecc_runner,
        "create_db_engine",
        lambda _ws, load_step: _FakeEccModule(f"reloaded:{Path(load_step.input.def_).name}"),
    )
    monkeypatch.setattr(dp_runner.ecc_runner, "save_data", lambda **_kw: True)
    monkeypatch.setattr(dp_runner, "run_analysis", lambda **_kw: None)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_sizer.runner.run_midplace_sizer",
        _fake_midplace_sizer,
    )

    ok = dp_runner.run_placement(workspace=cast(Any, workspace), step=cast(Any, step))
    assert ok is True
    assert ("coarse_gp", "in.def", "01_coarse_gp.def", 0.28) in events
    assert ("midplace_sizer", "01_coarse_gp.def", "02_midplace.def", True, False, 0.85) in events
    assert ("close_db", "initial_db") in events
    assert (
        "final_placement",
        "02_midplace.def",
        "final.def",
        "reloaded:02_midplace.def",
    ) in events
    assert (
        events.index(("coarse_gp", "in.def", "01_coarse_gp.def", 0.28))
        < events.index(("midplace_sizer", "01_coarse_gp.def", "02_midplace.def", True, False, 0.85))
        < events.index(
            ("final_placement", "02_midplace.def", "final.def", "reloaded:02_midplace.def")
        )
    )


def test_setup_rc_file_and_ecc_gr_guide_wiring(tmp_path, monkeypatch):
    gr_engine = lookup_schema("timing_opt.gr_engine")
    setup_rc = lookup_schema("timing_opt.setup_global_routing_rc")
    assert gr_engine is not None and gr_engine.default == "ecc"
    assert setup_rc is not None

    sizer_cfg = {
        "vt_suffixes": ["H7H", "H7R", "H7L"],
        "gr_engine": "ecc",
        "setup_stage": {
            "global_routing_rc": {
                "corner": "TYP_25/Cworst",
                "layers": {
                    "MET2": {
                        "resistance_ohm_per_um": 0.653,
                        "capacitance_pf_per_um": 0.0002698,
                    }
                },
                "vias": {"VIA1": {"resistance_ohm": 1.8}},
            }
        },
        "hold_stage": {
            "rc_mode": "global_routing",
            "global_routing_rc": {
                "corner": "MIN_m40/Cbest",
                "layers": {
                    "MET2": {
                        "resistance_ohm_per_um": 1.053,
                        "capacitance_pf_per_um": 0.00011035,
                    }
                },
                "vias": {"VIA1": {"resistance_ohm": 2.0}},
            },
        },
    }
    ws, step, workdir, sdc = _fake_workspace_and_step(
        tmp_path, sizer_cfg=sizer_cfg, step_name="timing_optimization"
    )
    script_dir = tmp_path / "scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    step.script.dir = script_dir
    step.script.sizer_env = script_dir / "setup.env"
    step.script.sizer_cmd = script_dir / "setup.cmd"
    step.script.sizer_hold_env = script_dir / "hold.env"
    step.script.sizer_hold_cmd = script_dir / "hold.cmd"
    monkeypatch.setattr(sizer_builder, "step_tcl_path", lambda _ws, _step: str(sdc))
    monkeypatch.setattr(sizer_builder, "min_corner_libs", lambda _ws: [Path(ws.pdk.libs[0])])
    monkeypatch.setattr(sizer_builder, "build_sub_flow", lambda **_kw: None)
    monkeypatch.setattr(sizer_builder, "build_checklist", lambda **_kw: None)

    sizer_builder.build_step_config(ws, step)
    setup_rc_file = script_dir / "setup.rc_file"
    assert setup_rc_file.is_file()
    setup_rc_txt = setup_rc_file.read_text(encoding="utf-8")
    assert "set_layer_rc -layer MET2 -resistance 0.000653 -capacitance 0.0002698" in setup_rc_txt
    assert "set_layer_rc -via VIA1 -resistance 0.0018" in setup_rc_txt
    sizer_env_txt = Path(step.script.sizer_env).read_text(encoding="utf-8")
    assert f"-setRCFile {setup_rc_file.resolve()}" in sizer_env_txt

    guide = tmp_path / "route.guide"
    guide.write_text("guide net_name\n", encoding="utf-8")
    sizer_builder.set_cmd_gr_guide(step.script.sizer_cmd, guide)
    setup_cmd_txt = Path(step.script.sizer_cmd).read_text(encoding="utf-8")
    assert f"-gr_guide {guide.resolve()}" in setup_cmd_txt

    sizer_builder.build_hold_config(ws, step, [Path(ws.pdk.libs[0])], gr_guide=guide)
    hold_rc_txt = (script_dir / "hold.rc_file").read_text(encoding="utf-8")
    typ_rc = "set_layer_rc -corner typ -layer MET2 -resistance 0.000653 -capacitance 0.0002698"
    min_rc = "set_layer_rc -corner min -layer MET2 -resistance 0.001053 -capacitance 0.00011035"
    assert typ_rc in hold_rc_txt
    assert min_rc in hold_rc_txt
    hold_cmd_txt = Path(step.script.sizer_hold_cmd).read_text(encoding="utf-8")
    assert f"-gr_guide {guide.resolve()}" in hold_cmd_txt
