"""Unit tests for the standalone C++20 ecc-placeopt tool adapter."""

from __future__ import annotations

import gzip
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import chipcompiler.cli.inspection.env_probe as env_probe
import chipcompiler.cli.inspection.tool_versions as tool_versions
from chipcompiler.data import (
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    ToolName,
    Workspace,
)
from chipcompiler.tools import ecc_placeopt, eda
from chipcompiler.tools.ecc_placeopt import (
    ECC_PLACEOPT_BINARY_ENV,
    ECC_PLACEOPT_ROOT_ENV,
    build_placeopt_argv,
    build_step,
    build_step_config,
    build_step_metrics,
    build_step_space,
    get_placeopt_command,
    get_placeopt_runtime,
    parse_placeopt_version,
    parse_telemetry_json,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
    placeopt_macro_ppa_path,
    placeopt_staging_def,
    placeopt_telemetry_path,
    resolve_placeopt_mode,
    resolve_step_mode,
    run_step,
)
from chipcompiler.utility import JsonReadError


def _make_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_workspace(
    tmp_path: Path,
    *,
    sizer_cfg: dict[str, Any] | None = None,
    geometry_snapshot: bool = False,
) -> Workspace:
    ws_dir = tmp_path / "ws"
    cfg_dir = ws_dir / "config"
    pdk_dir = tmp_path / "pdk"
    cfg_dir.mkdir(parents=True)
    (pdk_dir / "rc").mkdir(parents=True)
    (pdk_dir / "lib").mkdir(parents=True)

    late_captbl = pdk_dir / "rc" / "late.captbl"
    early_captbl = pdk_dir / "rc" / "early.captbl"
    late_captbl.write_text("CAPTABLE\n", encoding="utf-8")
    early_captbl.write_text("CAPTABLE\n", encoding="utf-8")

    typ_lib = pdk_dir / "lib" / "std_typ.lib"
    min_lib = pdk_dir / "lib" / "std_min.lib"
    sdc_file = pdk_dir / "demo.sdc"
    typ_lib.write_text("library(std_typ) {}\n", encoding="utf-8")
    min_lib.write_text("library(std_min) {}\n", encoding="utf-8")
    sdc_file.write_text("create_clock -period 1.0 [get_ports clk]\n", encoding="utf-8")

    db_json = cfg_dir / "db_ecc.json"
    dp_json = cfg_dir / "dreamplace_ecc.json"
    cts_json = cfg_dir / "cts_ecc.json"
    rt_json = cfg_dir / "routing_ecc.json"
    sizer_json = cfg_dir / "sizer_ecc.json"
    sta_json = cfg_dir / "sta_ecc.json"

    db_json.write_text("{}", encoding="utf-8")
    dp_json.write_text("{}", encoding="utf-8")
    cts_json.write_text("{}", encoding="utf-8")
    rt_json.write_text(
        json.dumps({"RT": {"-bottom_routing_layer": "MET2", "-top_routing_layer": "MET5"}}),
        encoding="utf-8",
    )
    sta_json.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "rc_corner": "Cworst", "path": [str(typ_lib)]},
                    {"corner": "MIN", "rc_corner": "Cbest", "path": [str(min_lib)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    sizer_payload = (
        sizer_cfg
        if sizer_cfg is not None
        else {
            "captbl": "rc/late.captbl",
            "early_res_captbl": "rc/early.captbl",
            "late_temp_c": 25.0,
            "early_temp_c": -40.0,
            "max_fanout": 32,
            "max_utilization": 0.96,
            "hold_margin": 0.05,
            "dont_use": ["*DEL*", "*X0*"],
            "setup_stage": {"global_routing_rc": {"corner": "TYP/Cworst"}},
            "hold_stage": {
                "global_routing_rc": {
                    "corner": "MIN/Cbest",
                    "layers": {
                        "MET2": {
                            "resistance_ohm_per_um": 0.1,
                            "capacitance_pf_per_um": 0.0001,
                        }
                    },
                    "vias": {},
                }
            },
            "placeopt": {"sta_threads": 4, "rt_threads": 4, "dr_mode": "fresh"},
        }
    )
    sizer_json.write_text(json.dumps(sizer_payload), encoding="utf-8")

    return cast(
        Workspace,
        SimpleNamespace(
            directory=ws_dir,
            design=SimpleNamespace(name="demo_top", top_module="demo_top"),
            pdk=SimpleNamespace(
                root=pdk_dir,
                libs=[typ_lib],
                tech=None,
                lefs=[],
                sdc=sdc_file,
                config_variant="",
            ),
            config={
                "db": db_json,
                "dreamplace": dp_json,
                "sizer": sizer_json,
                StepEnum.CTS.value: cts_json,
                StepEnum.ROUTING.value: rt_json,
                StepEnum.STA.value: sta_json,
            },
            flow=SimpleNamespace(read_only=False, data={"steps": []}, steps=lambda: []),
            parameters=SimpleNamespace(
                data={} if geometry_snapshot else {"geometry": {"snapshot": False}},
                path=None,
            ),
            options={},
        ),
    )


def test_registry_loads_ecc_placeopt():
    loaded = eda.load_tool(ToolName.PLACEOPT, check_dependency=False)
    assert loaded is ecc_placeopt


def test_binary_discovery_precedence(tmp_path, monkeypatch):
    explicit = _make_executable(tmp_path / "explicit" / "ecc-placeopt", "#!/bin/sh\nexit 0\n")
    root_dir = tmp_path / "install_prefix"
    root_bin = _make_executable(root_dir / "bin" / "ecc-placeopt", "#!/bin/sh\nexit 0\n")

    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(explicit))
    monkeypatch.setenv(ECC_PLACEOPT_ROOT_ENV, str(root_dir))
    assert get_placeopt_command() == [str(explicit.resolve())]

    monkeypatch.delenv(ECC_PLACEOPT_BINARY_ENV)
    assert get_placeopt_command() == [str(root_bin.resolve())]

    # Bundled runtime strips LD_LIBRARY_PATH and LD_PRELOAD for isolation.
    (root_dir / "lib" / "ecc-placeopt").mkdir(parents=True)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/some/host/lib")
    monkeypatch.setenv("LD_PRELOAD", "/some/preload.so")
    cmd, env = get_placeopt_runtime()
    assert cmd == [str(root_bin.resolve())]
    assert "LD_LIBRARY_PATH" not in env
    assert "LD_PRELOAD" not in env


def test_parse_placeopt_version():
    line = (
        "ecc-placeopt 0.1.0 (a85a6b07deadbeef, ECC-DreamPlace 90e33037, LibTorch 2.11.0, CUDA=off)"
    )
    parsed = parse_placeopt_version(line)
    assert parsed is not None
    assert parsed.version == "0.1.0"
    assert parsed.commit == "a85a6b07deadbeef"
    assert parsed.cuda == "off"
    assert parsed.major_minor_patch == (0, 1, 0)


def test_resolve_placeopt_modes():
    assert resolve_placeopt_mode("unified_flow").mode == "unified_flow"
    assert resolve_placeopt_mode(ToolName.PLACEOPT.value).mode == "unified_flow"

    preplace = resolve_placeopt_mode(StepEnum.PREPLACE.value)
    assert (preplace.mode, preplace.stop_after) == ("unified_flow", "preplace")

    placement = resolve_placeopt_mode(StepEnum.PLACEMENT.value)
    assert placement.mode == "place_opt_unified"

    topt = resolve_placeopt_mode(SkippableStepEnum.TIMING_OPT.value)
    assert (topt.mode, topt.resume_from, topt.stop_after) == (
        "route_opt_unified",
        "global_route",
        "post_gr",
    )

    leg = resolve_placeopt_mode(StepEnum.LEGALIZATION.value)
    assert leg.mode == "legalization"
    assert not leg.needs_sta
    assert not leg.writes_verilog


def test_build_placeopt_argv_and_config_manifest(tmp_path):
    ws = _make_workspace(tmp_path)
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    step = build_step(ws, ToolName.PLACEOPT.value, in_def, None)
    build_step_space(step)
    build_step_config(ws, step)

    manifest = json.loads(placeopt_cmd_manifest_path(step).read_text(encoding="utf-8"))
    argv = manifest["argv"]
    assert manifest["mode"] == "unified_flow"
    assert argv[:2] == ["--mode", "unified_flow"]
    assert "--captbl" in argv
    assert str(tmp_path / "pdk" / "rc" / "late.captbl") in argv
    assert "--early-res-captbl" in argv
    assert str(tmp_path / "pdk" / "rc" / "early.captbl") in argv
    assert "--late-temp-c" in argv and "25" in argv
    assert "--early-temp-c" in argv and "-40" in argv
    assert "--min-route-layer" in argv and "MET2" in argv
    assert "--max-route-layer" in argv and "MET5" in argv
    assert "--max-fanout" in argv and "32" in argv
    assert "--max-utilization" in argv and "0.96" in argv
    assert "--hold-margin" in argv and "0.05" in argv
    assert "--dr-mode" in argv and "fresh" in argv
    assert "--lib" in argv
    assert "--min-lib" in argv
    assert "--sdc" in argv
    assert "--dont-use" in argv
    assert "--telemetry-json" in argv


def test_run_step_success_gzip_io_and_telemetry(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path)
    in_def_gz = tmp_path / "in.def.gz"
    with gzip.open(in_def_gz, "wt", encoding="utf-8") as fh:
        fh.write("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n")

    fake_bin = _make_executable(
        tmp_path / "fake_bin" / "ecc-placeopt",
        """#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
def arg(flag):
    return args[args.index(flag) + 1]
in_def = pathlib.Path(arg("--def"))
assert in_def.is_file() and in_def.read_text().startswith("VERSION 5.8")
pathlib.Path(arg("--output-def")).write_text("VERSION 5.8 ;\\nDESIGN demo_top ;\\nEND DESIGN\\n")
pathlib.Path(arg("--output-verilog")).write_text("module demo_top(); endmodule\\n")
pathlib.Path(arg("--telemetry-json")).write_text(json.dumps({
    "design_name": "demo_top",
    "completed": True,
    "stopped_after": "",
    "failure_reason": "",
    "total_wall_ms": 1234.5,
    "stages": [
        {
            "stage": "post_gr",
            "wall_ms": 456.7,
            "setup_wns_ps": -12.5,
            "setup_tns_ps": -45.0,
            "hold_wns_ps": 3.2,
            "hold_tns_ps": 0.0,
            "drv_slew": 0,
            "drv_cap": 0,
            "drv_fanout": 0,
            "legal": True,
            "legal_violations": 0,
            "alive_insts": 420,
            "area_um2": 1024.0,
            "wirelength_dbu": 55000.0,
            "gr_overflow": 0.0,
            "dr_mode": "fresh",
        }
    ],
}))
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner.prepare_timing_context", lambda _ws, _step: None
    )

    step = build_step(ws, ToolName.PLACEOPT.value, in_def_gz, None)
    build_step_space(step)
    build_step_config(ws, step)

    assert run_step(ws, step) is True
    assert step.output.def_ is not None and Path(step.output.def_).is_file()
    assert step.output.verilog is not None and Path(step.output.verilog).is_file()
    with gzip.open(step.output.def_, "rt", encoding="utf-8") as fh:
        assert "DESIGN demo_top" in fh.read()

    tel = parse_telemetry_json(placeopt_telemetry_path(step))
    assert tel is not None
    assert tel.succeeded is True
    assert tel.final_stage is not None
    assert tel.final_stage.setup_wns_ps == pytest.approx(-12.5)
    assert tel.final_stage.legal is True

    metrics = build_step_metrics(ws, step)
    assert metrics is not None
    assert metrics.data["tool"] == ToolName.PLACEOPT.value
    assert metrics.data["setup_wns_ps"] == pytest.approx(-12.5)
    assert metrics.data["alive_insts"] == 420


def test_run_step_exit_codes_invalid_and_failure(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path)
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner.prepare_timing_context", lambda _ws, _step: None
    )

    # Exit code 2 -> StateEnum.Invalid
    bad_cli = _make_executable(
        tmp_path / "bad_cli" / "ecc-placeopt",
        "#!/bin/sh\necho 'ecc-placeopt: error: unknown option' >&2\nexit 2\n",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(bad_cli))
    step = build_step(ws, StepEnum.LEGALIZATION.value, in_def, None)
    build_step_space(step)
    build_step_config(ws, step)
    assert run_step(ws, step) is False
    assert step.subflow.steps[0]["state"] == StateEnum.Invalid.value

    # Exit code 1 -> StateEnum.Imcomplete, and runtime exception line is captured
    fail_bin = _make_executable(
        tmp_path / "fail_bin" / "ecc-placeopt",
        "#!/bin/sh\necho 'ecc-placeopt: failed to initialize SDC Tcl interpreter' >&2\nexit 1\n",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fail_bin))
    assert run_step(ws, step) is False
    assert step.subflow.steps[0]["state"] == StateEnum.Imcomplete.value
    from chipcompiler.tools.ecc_placeopt.runner import _first_fatal_log_line

    assert step.log.file is not None
    assert "failed to initialize SDC Tcl interpreter" in _first_fatal_log_line(step.log.file)


def test_doctor_probe_and_tool_versions(tmp_path, monkeypatch):
    fake_bin = _make_executable(
        tmp_path / "bin" / "ecc-placeopt",
        (
            "#!/bin/sh\n"
            'echo "ecc-placeopt 0.1.0 (a85a6b07, ECC-DreamPlace 90e33037, '
            'LibTorch 2.11.0, CUDA=off)"\n'
        ),
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))

    probe = env_probe.probe_ecc_placeopt()
    assert probe.component == "ecc-placeopt"
    assert probe.status == env_probe.PASS
    assert probe.required is True
    assert "v0.1.0" in probe.detail
    assert "CUDA=off" in probe.detail
    assert tool_versions.placeopt_version() == "0.1.0"

    monkeypatch.delenv(ECC_PLACEOPT_BINARY_ENV)
    monkeypatch.delenv(ECC_PLACEOPT_ROOT_ENV, raising=False)
    monkeypatch.setattr("chipcompiler.tools.ecc_placeopt.utility.get_placeopt_command", lambda: [])
    assert tool_versions.placeopt_version() == tool_versions.NOT_INSTALLED


def test_build_argv_rejects_invalid_utilization(tmp_path):
    ws = _make_workspace(tmp_path, sizer_cfg={"max_utilization": 1.5})
    step = build_step(ws, ToolName.PLACEOPT.value, tmp_path / "in.def", None)
    with pytest.raises(ValueError, match="max_utilization"):
        build_placeopt_argv(ws, step)


def test_default_dreamplace_json_normalized_for_native_modes(tmp_path):
    """Normalize real dreamplace_ecc.json default into native-compatible JSON."""
    repo_root = Path(__file__).resolve().parents[3]
    real_default_dp = (
        repo_root
        / "chipcompiler"
        / "tools"
        / "ecc_dreamplace"
        / "configs"
        / "defaults"
        / "dreamplace_ecc.json"
    )
    assert real_default_dp.is_file(), f"missing default dreamplace config: {real_default_dp}"

    ws = _make_workspace(tmp_path)
    ws.config["dreamplace"] = real_default_dp
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    # 1. unified_flow / placement canonical timing-window normalization
    for step_name in (ToolName.PLACEOPT.value, StepEnum.PLACEMENT.value):
        step = build_step(ws, step_name, in_def, None)
        build_step_space(step)
        build_step_config(ws, step)
        manifest = json.loads(placeopt_cmd_manifest_path(step).read_text(encoding="utf-8"))
        argv = manifest["argv"]
        cfg_idx = argv.index("--config") + 1
        emitted_cfg_path = Path(argv[cfg_idx])
        assert emitted_cfg_path == placeopt_dp_config_path(step)
        assert emitted_cfg_path != real_default_dp
        emitted = json.loads(emitted_cfg_path.read_text(encoding="utf-8"))
        assert emitted["timing_surrogate_mode"] == "lut_only"
        assert emitted["sizing_parameterization"] == "real_size"
        assert emitted["buffering_candidate_strategy"] == "discrete_net_gradient"
        assert emitted["joint_segment_virtual_density_enabled"] == 1
        assert emitted["flow_kind"] == "placement"

    # 2. diff_sizing mode normalization + design_inputs wiring
    ds_step = build_step(ws, StepEnum.DIFF_SIZING.value, in_def, None)
    build_step_space(ds_step)
    build_step_config(ws, ds_step)
    ds_cfg = json.loads(placeopt_dp_config_path(ds_step).read_text(encoding="utf-8"))
    assert ds_cfg["flow_kind"] == "sizing"
    assert ds_cfg["placement_sizing_mode"] == "size_only"
    assert ds_cfg["sizing_parameterization"] == "real_size"
    assert ds_cfg["timing_surrogate_mode"] == "lut_only"
    assert ds_cfg["timing_opt_enabled"] == 0
    assert ds_cfg["with_sta"] == 1
    assert ds_cfg["timing_action_gradient_mode"] == "lut_action"
    assert ds_cfg["diff_sizing_continuous_steps"] == 0
    assert isinstance(ds_cfg["diff_sizing_optimization_flows"], list)
    assert ds_cfg["design_inputs"]["lib_paths"]
    assert ds_cfg["design_inputs"]["sdc_path"]
    assert ds_cfg["design_inputs"]["timing_mode"] == "model_only"

    # 3. macro_placement / legalization disable STA and Star carrier
    for step_name in (StepEnum.MACRO_PLACEMENT.value, StepEnum.LEGALIZATION.value):
        step = build_step(ws, step_name, in_def, None)
        build_step_space(step)
        build_step_config(ws, step)
        cfg = json.loads(placeopt_dp_config_path(step).read_text(encoding="utf-8"))
        assert cfg["with_sta"] == 0
        assert cfg["timing_opt_enabled"] == 0
        assert cfg["timing_placement_carrier"] == "direct_loss"
        assert cfg["timing_surrogate_mode"] == "lut_only"


def test_dr_mode_sta_backend_enums_and_shared_mode_override(tmp_path):
    """Verify Python CLI enums match native C++ and effective mode is resolved once."""
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    # Valid native dr_mode values + alias
    for raw_mode, expected in (
        ("fresh", "fresh"),
        ("resident", "resident"),
        ("verified-native-gr", "verified-native-gr"),
        ("verified_native_gr", "verified-native-gr"),
    ):
        ws = _make_workspace(
            tmp_path / f"ok_{raw_mode}",
            sizer_cfg={"placeopt": {"dr_mode": raw_mode}},
        )
        step = build_step(ws, ToolName.PLACEOPT.value, in_def, None)
        build_step_space(step)
        argv = build_placeopt_argv(ws, step)
        assert argv[argv.index("--dr-mode") + 1] == expected

    # Legacy invalid dr_mode values are rejected
    for bad_mode in ("skip", "none", "off", "existing"):
        ws = _make_workspace(
            tmp_path / f"bad_{bad_mode}",
            sizer_cfg={"placeopt": {"dr_mode": bad_mode}},
        )
        step = build_step(ws, ToolName.PLACEOPT.value, in_def, None)
        build_step_space(step)
        with pytest.raises(ValueError, match="dr_mode"):
            build_placeopt_argv(ws, step)

    # Explicit enable_detailed_route flag
    ws_nodr = _make_workspace(
        tmp_path / "nodr", sizer_cfg={"placeopt": {"enable_detailed_route": False}}
    )
    step_nodr = build_step(ws_nodr, ToolName.PLACEOPT.value, in_def, None)
    build_step_space(step_nodr)
    argv_nodr = build_placeopt_argv(ws_nodr, step_nodr)
    assert argv_nodr[argv_nodr.index("--enable-detailed-route") + 1] == "0"

    # STA backend enum matches native C++ (opensta, ista_inc, ista; rejects ieco)
    for ok_sta in ("opensta", "ista_inc", "ista"):
        ws = _make_workspace(
            tmp_path / f"sta_{ok_sta}",
            sizer_cfg={"placeopt": {"sta_backend": ok_sta}},
        )
        step = build_step(ws, ToolName.PLACEOPT.value, in_def, None)
        build_step_space(step)
        argv = build_placeopt_argv(ws, step)
        assert argv[argv.index("--sta-backend") + 1] == ok_sta

    ws_bad_sta = _make_workspace(
        tmp_path / "sta_ieco",
        sizer_cfg={"placeopt": {"sta_backend": "ieco"}},
    )
    step_bad_sta = build_step(ws_bad_sta, ToolName.PLACEOPT.value, in_def, None)
    build_step_space(step_bad_sta)
    with pytest.raises(ValueError, match="sta_backend"):
        build_placeopt_argv(ws_bad_sta, step_bad_sta)

    # Shared mode override via sizer.placeopt.mode applies to both manifest and resolve_step_mode
    ws_ov = _make_workspace(tmp_path / "override", sizer_cfg={"placeopt": {"mode": "legalization"}})
    step_ov = build_step(ws_ov, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step_ov)
    build_step_config(ws_ov, step_ov)
    resolved = resolve_step_mode(ws_ov, step_ov)
    manifest = json.loads(placeopt_cmd_manifest_path(step_ov).read_text(encoding="utf-8"))
    assert resolved.mode == "legalization"
    assert resolved.writes_verilog is False
    assert manifest["mode"] == "legalization"
    assert manifest["writes_verilog"] is False
    assert manifest["staging_verilog"] is None


def test_telemetry_preserves_pre_dr_provenance(tmp_path):
    """Verify metrics_stage=='pre_dr' is preserved and never promoted as post-DR timing."""
    ws = _make_workspace(tmp_path)
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, ToolName.PLACEOPT.value, in_def, None)
    build_step_space(step)

    tel_path = placeopt_telemetry_path(step)
    tel_path.parent.mkdir(parents=True, exist_ok=True)
    tel_path.write_text(
        json.dumps(
            {
                "design_name": "demo_top",
                "completed": True,
                "stopped_after": "",
                "failure_reason": "",
                "total_wall_ms": 9876.5,
                "stages": [
                    {
                        "stage": "detailed_route",
                        "wall_ms": 120.0,
                        "setup_wns_ps": -210.0,
                        "setup_tns_ps": -60000.0,
                        "hold_wns_ps": -1.1,
                        "hold_tns_ps": -1.2,
                        "drv_slew": 0,
                        "drv_cap": 0,
                        "drv_fanout": 0,
                        "legal": True,
                        "legal_violations": 0,
                        "alive_insts": 1000,
                        "area_um2": 5000.0,
                        "wirelength_dbu": 100000.0,
                        "gr_overflow": 1.5,
                        "dr_mode": "verified-native-gr",
                        "metrics_stage": "pre_dr",
                        "checkpoint_def": "/tmp/ckpt/final.def",
                        "checkpoint_verilog": "/tmp/ckpt/final.v",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    parsed = parse_telemetry_json(tel_path)
    assert parsed is not None and parsed.final_stage is not None
    assert parsed.final_stage.metrics_stage == "pre_dr"
    assert parsed.final_stage.checkpoint_def == "/tmp/ckpt/final.def"
    assert parsed.final_stage.checkpoint_verilog == "/tmp/ckpt/final.v"

    metrics = build_step_metrics(ws, step)
    assert metrics is not None
    assert metrics.data["final_stage"] == "detailed_route"
    assert metrics.data["final_metrics_stage"] == "pre_dr"
    assert metrics.data["checkpoint_def"] == "/tmp/ckpt/final.def"
    assert metrics.data["checkpoint_verilog"] == "/tmp/ckpt/final.v"
    # Pre-DR timing must NOT be promoted to top-level post-DR timing fields
    assert metrics.data["setup_wns_ps"] is None
    assert metrics.data["setup_tns_ps"] is None
    assert metrics.data["hold_wns_ps"] is None
    assert metrics.data["hold_tns_ps"] is None
    # Explicit pre-DR provenance fields preserve the values
    assert metrics.data["pre_dr_setup_wns_ps"] == pytest.approx(-210.0)
    assert metrics.data["pre_dr_setup_tns_ps"] == pytest.approx(-60000.0)
    assert metrics.data["pre_dr_hold_wns_ps"] == pytest.approx(-1.1)
    assert metrics.data["stages"][0]["metrics_stage"] == "pre_dr"


def test_macro_skip_gzip_conversion_and_stale_ppa_cleanup(tmp_path, monkeypatch):
    """Verify skipped macro placement converts plain DEF -> .def.gz and cleans stale PPA."""
    ws = _make_workspace(tmp_path)
    plain_in_def = tmp_path / "in.def"
    plain_in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    # 1. Skipped macro placement converts plain .def input to valid .def.gz output
    skip_bin = _make_executable(
        tmp_path / "skip_macro" / "ecc-placeopt",
        """#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
ppa = pathlib.Path(args[args.index("--ppa") + 1])
ppa.parent.mkdir(parents=True, exist_ok=True)
ppa.write_text(json.dumps({"executed": False, "status": "skipped"}))
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(skip_bin))
    step = build_step(ws, StepEnum.MACRO_PLACEMENT.value, plain_in_def, None)
    build_step_space(step)
    build_step_config(ws, step)
    assert run_step(ws, step) is True
    assert step.output.def_ is not None and Path(step.output.def_).suffix == ".gz"
    with gzip.open(step.output.def_, "rt", encoding="utf-8") as fh:
        assert "DESIGN demo_top" in fh.read()

    # 2. Stale macro_ppa.json (executed=False) is purged before launch so a broken run cannot pass
    assert placeopt_macro_ppa_path(step).is_file()
    broken_bin = _make_executable(
        tmp_path / "broken_macro" / "ecc-placeopt",
        "#!/bin/sh\nexit 0\n",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(broken_bin))
    assert run_step(ws, step) is False
    assert step.subflow.steps[0]["state"] == StateEnum.Imcomplete.value


def test_step_boundaries_preserved_in_manifest_and_runner(tmp_path, monkeypatch):
    """Verify preplace, cts, and timing_optimization keep exact stage boundaries."""
    ws = _make_workspace(tmp_path)
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    captured_argv_path = tmp_path / "captured_argv.json"
    fake_bin = _make_executable(
        tmp_path / "capture_bin" / "ecc-placeopt",
        f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(captured_argv_path)!r}).write_text(json.dumps(args))
def arg(flag):
    return args[args.index(flag) + 1]
pathlib.Path(arg("--output-def")).write_text("VERSION 5.8 ;\\nDESIGN demo_top ;\\nEND DESIGN\\n")
if "--output-verilog" in args:
    pathlib.Path(arg("--output-verilog")).write_text("module demo_top(); endmodule\\n")
pathlib.Path(arg("--telemetry-json")).write_text(json.dumps({{
    "design_name": "demo_top", "completed": True, "stopped_after": "",
    "failure_reason": "", "total_wall_ms": 10.0, "stages": []
}}))
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner.prepare_timing_context", lambda _ws, _step: None
    )

    cases = (
        (StepEnum.PREPLACE.value, "unified_flow", None, "preplace"),
        (StepEnum.CTS.value, "ccopt_unified", None, None),
        (StepEnum.ROUTING.value, "route_opt_unified", None, None),
        (SkippableStepEnum.TIMING_OPT.value, "route_opt_unified", "global_route", "post_gr"),
    )
    for step_name, expected_mode, expected_resume, expected_stop in cases:
        step = build_step(ws, step_name, in_def, None)
        build_step_space(step)
        build_step_config(ws, step)
        manifest = json.loads(placeopt_cmd_manifest_path(step).read_text(encoding="utf-8"))
        assert run_step(ws, step) is True
        runner_argv = json.loads(captured_argv_path.read_text(encoding="utf-8"))

        for argv in (manifest["argv"], runner_argv):
            assert argv[argv.index("--mode") + 1] == expected_mode
            if expected_resume is not None:
                assert argv[argv.index("--resume-from") + 1] == expected_resume
            else:
                assert "--resume-from" not in argv
            if expected_stop is not None:
                assert argv[argv.index("--stop-after") + 1] == expected_stop
            else:
                assert "--stop-after" not in argv


def test_strict_dreamplace_config_errors(tmp_path, monkeypatch):
    """Verify missing, malformed, or non-mapping dreamplace config fails loudly."""
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    # 1. Missing file
    ws_missing = _make_workspace(tmp_path / "missing")
    ws_missing.config["dreamplace"] = tmp_path / "does_not_exist.json"
    step_missing = build_step(ws_missing, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step_missing)
    with pytest.raises(FileNotFoundError):
        build_placeopt_argv(ws_missing, step_missing)

    # 2. Malformed JSON -> JsonReadError + StateEnum.Invalid in runner
    ws_bad_json = _make_workspace(tmp_path / "bad_json")
    Path(ws_bad_json.config["dreamplace"]).write_text("{not valid json", encoding="utf-8")
    step_bad = build_step(ws_bad_json, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step_bad)
    with pytest.raises(JsonReadError):
        build_placeopt_argv(ws_bad_json, step_bad)

    fake_bin = _make_executable(tmp_path / "noop" / "ecc-placeopt", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner.prepare_timing_context", lambda _ws, _step: None
    )
    assert run_step(ws_bad_json, step_bad) is False
    assert step_bad.subflow.steps[0]["state"] == StateEnum.Invalid.value

    # 3. Non-mapping JSON root (array) -> ValueError
    ws_arr = _make_workspace(tmp_path / "arr")
    Path(ws_arr.config["dreamplace"]).write_text("[1, 2, 3]", encoding="utf-8")
    step_arr = build_step(ws_arr, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step_arr)
    with pytest.raises(ValueError, match="JSON object"):
        build_placeopt_argv(ws_arr, step_arr)


def test_temp_input_def_unique_and_safe_cleanup(tmp_path, monkeypatch):
    """Verify .def.gz decompresses to unique temp file without touching workdir/input.def."""
    ws = _make_workspace(tmp_path)
    in_def_gz = tmp_path / "in.def.gz"
    with gzip.open(in_def_gz, "wt", encoding="utf-8") as fh:
        fh.write("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n")

    seen_def_path = tmp_path / "seen_def.txt"
    fake_bin = _make_executable(
        tmp_path / "check_tmp" / "ecc-placeopt",
        f"""#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
def arg(flag):
    return args[args.index(flag) + 1]
pathlib.Path({str(seen_def_path)!r}).write_text(arg("--def"))
pathlib.Path(arg("--output-def")).write_text("VERSION 5.8 ;\\nDESIGN demo_top ;\\nEND DESIGN\\n")
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))

    step = build_step(ws, StepEnum.LEGALIZATION.value, in_def_gz, None)
    build_step_space(step)
    build_step_config(ws, step)
    workdir = placeopt_staging_def(step).parent
    sentinel = workdir / "input.def"
    sentinel.write_text("USER SENTINEL\n", encoding="utf-8")

    assert run_step(ws, step) is True
    used_def = Path(seen_def_path.read_text(encoding="utf-8"))
    assert used_def != sentinel
    assert used_def.name.startswith(".input_") and used_def.suffix == ".def"
    assert not used_def.exists()
    assert sentinel.read_text(encoding="utf-8") == "USER SENTINEL\n"

    # Corrupted .def.gz cleans up its partial temp file on failure
    bad_gz = tmp_path / "corrupt.def.gz"
    bad_gz.write_bytes(b"\x1f\x8b\x08\x00corrupt_payload")
    step_bad = build_step(ws, StepEnum.LEGALIZATION.value, bad_gz, None)
    build_step_space(step_bad)
    assert run_step(ws, step_bad) is False
    bad_workdir = placeopt_staging_def(step_bad).parent
    assert list(bad_workdir.glob(".input_*.def")) == []


def test_legalization_preserves_input_verilog_for_downstream_steps(tmp_path, monkeypatch):
    """Geometry-only legalization passes through input.verilog to output.verilog."""
    ws = _make_workspace(tmp_path)
    in_def = tmp_path / "cts.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    in_v = tmp_path / "cts.v"
    in_v.write_text("module demo_top(input clk); endmodule\n", encoding="utf-8")

    fake_bin = _make_executable(
        tmp_path / "leg_bin" / "ecc-placeopt",
        """#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
assert "--output-verilog" not in args
pathlib.Path(args[args.index("--output-def") + 1]).write_text(
    "VERSION 5.8 ;\\nDESIGN demo_top ;\\nEND DESIGN\\n"
)
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))

    step = build_step(ws, StepEnum.LEGALIZATION.value, in_def, in_v)
    build_step_space(step)
    build_step_config(ws, step)
    assert step.output.db is None
    assert run_step(ws, step) is True
    assert step.output.def_ is not None and Path(step.output.def_).is_file()
    assert step.output.verilog is not None and Path(step.output.verilog).is_file()
    with gzip.open(step.output.verilog, "rt", encoding="utf-8") as fh:
        assert "module demo_top" in fh.read()


def test_hold_stage_margin_and_workspace_place_params(tmp_path):
    """Canonical hold_stage.hold_margin and place.* parameters propagate into placeopt."""
    ws = _make_workspace(
        tmp_path,
        sizer_cfg={"hold_stage": {"hold_margin": 0.12}},
    )
    ws.parameters.data = {"dreamplace": {"target_density": 0.65}}
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    build_step_config(ws, step)
    manifest = json.loads(placeopt_cmd_manifest_path(step).read_text(encoding="utf-8"))
    argv = manifest["argv"]
    assert argv[argv.index("--hold-margin") + 1] == "0.12"
    dp_cfg = json.loads(placeopt_dp_config_path(step).read_text(encoding="utf-8"))
    assert dp_cfg["target_density"] == pytest.approx(0.65)


def test_run_step_exports_geometry_snapshot_when_requested(tmp_path, monkeypatch):
    """Default geometry.snapshot=True exports geometry.manifest and satisfies check_step_result."""
    from chipcompiler.engine.flow.workspace import FlowWorkspace

    ws = _make_workspace(tmp_path, geometry_snapshot=True)
    ws.logger = SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None)  # type: ignore[attr-defined]
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    fake_bin = _make_executable(
        tmp_path / "snap_bin" / "ecc-placeopt",
        """#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
def arg(flag):
    return args[args.index(flag) + 1]
pathlib.Path(arg("--output-def")).write_text("VERSION 5.8 ;\\nDESIGN demo_top ;\\nEND DESIGN\\n")
pathlib.Path(arg("--output-verilog")).write_text("module demo_top(); endmodule\\n")
pathlib.Path(arg("--telemetry-json")).write_text(json.dumps({
    "design_name": "demo_top", "completed": True, "stopped_after": "",
    "failure_reason": "", "total_wall_ms": 10.0, "stages": []
}))
""",
    )
    monkeypatch.setenv(ECC_PLACEOPT_BINARY_ENV, str(fake_bin))
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner.prepare_timing_context", lambda _ws, _step: None
    )

    events: list[str] = []

    class FakeECCToolsModule:
        ecc = None

        def init_config(self, **_kwargs):
            events.append("init_config")

        def init_techlef(self, _tech):
            events.append("init_techlef")

        def init_lefs(self, _lefs):
            events.append("init_lefs")

        def read_def(self, path):
            assert Path(path).is_file()
            events.append("read_def")
            return True

        def geometry_snapshot_save(self, *, output_dir, **_kwargs):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            lines = [
                "schema_version=1",
                "shape_count=0",
                "owner_count=0",
                "payload_size=0",
            ]
            for name in (
                "meta",
                "shapes",
                "owners",
                "payload",
                "names",
                "name_index",
                "sidmap",
                "view",
            ):
                (out / f"{name}.bin").write_bytes(b"")
                lines.append(f"{name}={name}.bin")
            (out / "geometry.manifest").write_text("\n".join(lines) + "\n", encoding="utf-8")
            events.append("geometry_snapshot_save")
            return True

        def close(self):
            events.append("close")

    monkeypatch.setattr("chipcompiler.tools.ecc.module.ECCToolsModule", FakeECCToolsModule)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.geometry_reuse.publish_reused_geometry", lambda *_a, **_k: False
    )
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.runner.publish_reused_geometry", lambda *_a, **_k: False
    )
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.runner.deduplicate_step_geometry", lambda *_a, **_k: None
    )

    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    build_step_config(ws, step)
    assert step.output.geometry is not None
    assert step.output.geometry_manifest is not None
    assert run_step(ws, step) is True
    assert events == [
        "init_config",
        "init_techlef",
        "init_lefs",
        "read_def",
        "geometry_snapshot_save",
        "close",
    ]
    assert step.output.geometry_manifest.is_file()
    flow_ws = FlowWorkspace.__new__(FlowWorkspace)
    assert flow_ws.check_step_result(step) is True

    # Geometry snapshot export failure rolls back published outputs and fails save stage.
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.runner._export_geometry_snapshot",
        lambda _ws, _step, _def: False,
    )
    assert run_step(ws, step) is False
    assert step.subflow.steps[1]["state"] == StateEnum.Imcomplete.value
    assert not step.output.geometry_manifest.exists()
    assert step.output.def_ is not None and not Path(step.output.def_).exists()


def test_certified_three_stage_cli_flag_parity(tmp_path):
    """3-stage unified flow (placement, cts, routing) emits certified CLI flags by default."""
    ws = _make_workspace(tmp_path, sizer_cfg={"max_fanout": 32, "max_utilization": 0.96})
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    # 1. placement -> place_opt_unified with Phase-2 physyn, 2-tier HFN, ConeOpt, and RT config
    pl = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(pl)
    build_step_config(ws, pl)
    pl_argv = json.loads(placeopt_cmd_manifest_path(pl).read_text(encoding="utf-8"))["argv"]
    assert pl_argv[:2] == ["--mode", "place_opt_unified"]
    assert "--rt-config" in pl_argv
    assert pl_argv[pl_argv.index("--phase2-engine") + 1] == "physyn"
    assert pl_argv[pl_argv.index("--phase2-max-cones") + 1] == "10"
    assert pl_argv[pl_argv.index("--enable-two-tier-hfn") + 1] == "1"
    assert pl_argv[pl_argv.index("--cone-opt-windows") + 1] == "2"
    assert pl_argv[pl_argv.index("--cone-opt-area-budget") + 1] == "0.03"
    assert "--dr-mode" not in pl_argv

    # 2. cts -> ccopt_unified through post_cts with post-CTS opt enabled
    cts = build_step(ws, StepEnum.CTS.value, in_def, None)
    build_step_space(cts)
    build_step_config(ws, cts)
    cts_argv = json.loads(placeopt_cmd_manifest_path(cts).read_text(encoding="utf-8"))["argv"]
    assert cts_argv[:2] == ["--mode", "ccopt_unified"]
    assert "--cts-config" in cts_argv
    assert "--stop-after" not in cts_argv
    assert cts_argv[cts_argv.index("--enable-post-cts-opt") + 1] == "1"

    # 3. routing -> route_opt_unified through resident DR by default
    rt = build_step(ws, StepEnum.ROUTING.value, in_def, None)
    build_step_space(rt)
    build_step_config(ws, rt)
    rt_argv = json.loads(placeopt_cmd_manifest_path(rt).read_text(encoding="utf-8"))["argv"]
    assert rt_argv[:2] == ["--mode", "route_opt_unified"]
    assert "--rt-config" in rt_argv
    assert "--stop-after" not in rt_argv
    assert rt_argv[rt_argv.index("--enable-detailed-route") + 1] == "1"
    assert rt_argv[rt_argv.index("--dr-mode") + 1] == "resident"


def test_pdk_override_macro_and_io_hold_libs_preserved(tmp_path):
    """Extra pdk.overrides.libs macros and ICS55 v2 FF IO libs are forwarded to ecc-placeopt."""
    ws = _make_workspace(tmp_path)
    lib_dir = tmp_path / "pdk" / "lib"
    std_tt = lib_dir / "ics55_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ics55_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_lib = lib_dir / "sram_4096x64.lib"
    for p in (std_tt, std_ff, io_tt, io_ff, sram_lib):
        p.write_text("library(x) {}\n", encoding="utf-8")

    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "rc_corner": "Cworst", "path": [str(std_tt)]},
                    {"corner": "MIN", "rc_corner": "Cbest", "path": [str(std_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    ws.pdk.libs = [std_tt, io_tt, sram_lib]
    ws.pdk.config_variant = "ics55-v2"  # type: ignore[attr-defined]

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    late_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--lib"]
    early_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--min-lib"]
    assert str(std_tt) in late_libs
    assert str(io_tt) in late_libs
    assert str(sram_lib) in late_libs
    assert str(std_ff) in early_libs
    assert str(io_ff) in early_libs
    assert str(sram_lib) in early_libs
    assert str(std_tt) not in early_libs
    assert str(io_tt) not in early_libs


def test_late_libs_prefer_max_corner_for_ics55_v2_and_match_ss_io(tmp_path):
    """Multi-corner ICS55 v2 selects MAX ss libs (plus matching ss IO & macros), not TYP tt."""
    ws = _make_workspace(
        tmp_path,
        sizer_cfg={
            "setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}},
            "hold_stage": {"global_routing_rc": {"corner": "MIN_m40/Cbest"}},
        },
    )
    lib_dir = tmp_path / "pdk" / "lib"
    std_ss = lib_dir / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
    std_tt = lib_dir / "ICsprout55_9TSVT_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ICsprout55_9TSVT_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ss = lib_dir / "ics55_io_ss_v1p08_v2p97_125c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_ss = lib_dir / "sram_ss1p08v125c.lib"
    sram_tt = lib_dir / "sram_tt1p2v25c.lib"
    sram_ff = lib_dir / "sram_ff1p32vm40c.lib"
    pll_lib = lib_dir / "custom_pll.lib"
    for p in (std_ss, std_tt, std_ff, io_tt, io_ss, io_ff, sram_ss, sram_tt, sram_ff, pll_lib):
        p.write_text("library(x) {}\n", encoding="utf-8")

    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(std_ss), str(sram_ss)]},
                    {"corner": "TYP", "path": [str(std_tt), str(sram_tt)]},
                    {"corner": "MIN", "path": [str(std_ff), str(sram_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    # Even when pdk.overrides.libs carries TT stdcell + TT IO + extra PLL lib,
    # late libs must stay pure MAX (SS) without leaking TT stdcell/IO libs.
    ws.pdk.libs = [std_tt, io_tt, pll_lib]
    ws.pdk.config_variant = "ics55-v2"  # type: ignore[attr-defined]

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    late_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--lib"]
    early_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--min-lib"]
    assert str(std_ss) in late_libs
    assert str(sram_ss) in late_libs
    assert str(io_ss) in late_libs
    assert str(pll_lib) in late_libs
    assert str(std_tt) not in late_libs
    assert str(io_tt) not in late_libs
    assert str(sram_tt) not in late_libs
    assert str(std_ff) in early_libs
    assert str(sram_ff) in early_libs
    assert str(io_ff) in early_libs
    assert str(pll_lib) in early_libs
    assert str(std_ss) not in early_libs
    assert str(std_tt) not in early_libs

    # Default ICS55 v2 workspaces (without pdk.overrides.libs) have SS libs in
    # workspace.pdk.libs; those MAX-corner libs must NEVER leak into --min-lib.
    ws.pdk.libs = [std_ss, pll_lib]
    argv_default_ss = build_placeopt_argv(ws, step)
    late_default_ss = [
        argv_default_ss[i + 1] for i, tok in enumerate(argv_default_ss) if tok == "--lib"
    ]
    early_default_ss = [
        argv_default_ss[i + 1] for i, tok in enumerate(argv_default_ss) if tok == "--min-lib"
    ]
    assert late_default_ss == [str(std_ss), str(sram_ss), str(pll_lib)]
    assert early_default_ss == [str(std_ff), str(sram_ff), str(pll_lib)]
    assert str(std_ss) not in early_default_ss

    # Single-corner PDK without MAX group cleanly falls back to TYP.
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps({"liberty": [{"corner": "TYP", "path": [str(std_tt)]}]}),
        encoding="utf-8",
    )
    ws.pdk.libs = [std_tt, pll_lib]
    argv_single = build_placeopt_argv(ws, step)
    late_single = [argv_single[i + 1] for i, tok in enumerate(argv_single) if tok == "--lib"]
    assert late_single == [str(std_tt), str(pll_lib)]


def test_rcx_preroute_captab_auto_discovery_and_temperature_resolution(tmp_path):
    """Auto-discover OPEN_CAPTAB 1.0 pre-route CapTables and STA/RCX temperatures cleanly."""
    ws = _make_workspace(tmp_path, sizer_cfg={})
    tech_dir = tmp_path / "pdk" / "techfile"
    signoff_dir = tech_dir / "signoff"
    preroute_dir = tech_dir / "preRoute"
    signoff_dir.mkdir(parents=True)
    preroute_dir.mkdir(parents=True)

    # Signoff pattern tables lack pre-route markers; sibling preRoute/*.captab carry OPEN_CAPTAB.
    for corner_name in ("TYP", "RCbest", "RCworst", "Cbest", "Cworst"):
        (signoff_dir / f"demo_{corner_name}.captab").write_text(
            "SIGNOFF_2P5D_PATTERN_TABLE\n", encoding="utf-8"
        )
        (preroute_dir / f"demo_{corner_name}.captab").write_text(
            "# OpenCapTab 1.0\nFORMAT   OPEN_CAPTAB 1.0\nTEMP_C   25.0\n", encoding="utf-8"
        )

    rcx_json = tmp_path / "ws" / "config" / "rcx_ecc.json"
    rcx_json.write_text(
        json.dumps(
            {
                "corners": [
                    {
                        "name": "TYPICAL",
                        "temperature": [25],
                        "captab_file": str(signoff_dir / "demo_TYP.captab"),
                    },
                    {
                        "name": "RCbest",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_RCbest.captab"),
                    },
                    {
                        "name": "RCworst",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_RCworst.captab"),
                    },
                    {
                        "name": "Cbest",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_Cbest.captab"),
                    },
                    {
                        "name": "Cworst",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_Cworst.captab"),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    ws.config[StepEnum.RCX.value] = rcx_json
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {
                        "corner": "MAX",
                        "temperature": 125,
                        "path": [str(tmp_path / "pdk" / "lib" / "std_typ.lib")],
                    },
                    {
                        "corner": "MIN",
                        "temperature": -40,
                        "path": [str(tmp_path / "pdk" / "lib" / "std_min.lib")],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.ROUTING.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    assert argv[argv.index("--captbl") + 1] == str(preroute_dir / "demo_Cworst.captab")
    assert argv[argv.index("--early-res-captbl") + 1] == str(preroute_dir / "demo_Cbest.captab")
    assert "--early-captbl" not in argv
    assert argv[argv.index("--late-temp-c") + 1] == "125"
    assert argv[argv.index("--early-temp-c") + 1] == "-40"

    # Corner fallback (no Cworst/Cbest -> RCworst) and RCX temperature fallback when STA has none.
    rcx_json.write_text(
        json.dumps(
            {
                "corners": [
                    {
                        "name": "RCbest",
                        "temperature": [-20, 110],
                        "preroute_captab_file": str(preroute_dir / "demo_RCbest.captab"),
                    },
                    {
                        "name": "RCworst",
                        "temperature": [-20, 110],
                        "captab_file": str(preroute_dir / "demo_RCworst.captab"),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "path": [str(tmp_path / "pdk" / "lib" / "std_typ.lib")]}
                ]
            }
        ),
        encoding="utf-8",
    )
    argv_fb = build_placeopt_argv(ws, step)
    assert argv_fb[argv_fb.index("--captbl") + 1] == str(preroute_dir / "demo_RCworst.captab")
    assert argv_fb[argv_fb.index("--early-res-captbl") + 1] == str(
        preroute_dir / "demo_RCworst.captab"
    )
    assert argv_fb[argv_fb.index("--late-temp-c") + 1] == "110"
    assert argv_fb[argv_fb.index("--early-temp-c") + 1] == "-20"

    # Explicit sizer_ecc.json overrides always win over RCX auto-discovery.
    explicit_late = tmp_path / "pdk" / "rc" / "late.captbl"
    explicit_early = tmp_path / "pdk" / "rc" / "early.captbl"
    Path(ws.config["sizer"]).write_text(
        json.dumps(
            {
                "captbl": str(explicit_late),
                "early_captbl": str(explicit_early),
                "late_temp_c": 85,
                "early_temp_c": 0,
            }
        ),
        encoding="utf-8",
    )
    argv_ov = build_placeopt_argv(ws, step)
    assert argv_ov[argv_ov.index("--captbl") + 1] == str(explicit_late)
    assert argv_ov[argv_ov.index("--early-captbl") + 1] == str(explicit_early)
    assert "--early-res-captbl" not in argv_ov
    assert argv_ov[argv_ov.index("--late-temp-c") + 1] == "85"
    assert argv_ov[argv_ov.index("--early-temp-c") + 1] == "0"


def test_real_binary_smoke_if_configured():
    binary = os.environ.get(ECC_PLACEOPT_BINARY_ENV, "").strip()
    if not binary or not Path(binary).is_file():
        pytest.skip("ECC_PLACEOPT_BINARY not set")
    probe = env_probe.probe_ecc_placeopt()
    assert probe.status == env_probe.PASS
    assert probe.required is True
    assert "v0.1.0" in probe.detail
    assert tool_versions.placeopt_version().startswith("0.1.")
