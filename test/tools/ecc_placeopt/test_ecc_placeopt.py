"""Tests for standalone C++20 ecc-placeopt integration."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from chipcompiler.cli.inspection import env_probe, tool_versions
from chipcompiler.data import SkippableStepEnum, StepEnum, ToolName
from chipcompiler.tools import ecc_placeopt, eda
from chipcompiler.tools.ecc_placeopt import (
    ECC_PLACEOPT_BINARY_ENV,
    ECC_PLACEOPT_ROOT_ENV,
    build_placeopt_argv,
    build_step,
    build_step_config,
    build_step_space,
    get_placeopt_command,
    get_placeopt_runtime,
    parse_placeopt_version,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
    placeopt_telemetry_path,
    resolve_placeopt_mode,
    resolve_step_mode,
)
from chipcompiler.tools.ecc_placeopt.metrics import build_step_metrics, parse_telemetry_json

from ._helpers import _make_executable, _make_workspace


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
    monkeypatch.setenv("ECOS_ATTEMPT_ID", "att-123")
    monkeypatch.setenv("ECOS_TOOL_RESULT_PATH", "/tmp/result.json")
    monkeypatch.setenv("ECOS_CRASH_PIPE_FD", "9")
    monkeypatch.delenv("ECOS_TOOL_RESULT_DIR_FD", raising=False)
    cmd, env = get_placeopt_runtime()
    assert cmd == [str(root_bin.resolve())]
    assert "LD_LIBRARY_PATH" not in env
    assert "LD_PRELOAD" not in env
    assert "ECOS_ATTEMPT_ID" not in env
    assert "ECOS_TOOL_RESULT_PATH" not in env
    assert "ECOS_CRASH_PIPE_FD" not in env

    # Preserve SPI v1 env vars when ECOS_TOOL_RESULT_DIR_FD is explicitly wired.
    monkeypatch.setenv("ECOS_TOOL_RESULT_DIR_FD", "11")
    _, spi_env = get_placeopt_runtime()
    assert spi_env.get("ECOS_ATTEMPT_ID") == "att-123"
    assert spi_env.get("ECOS_TOOL_RESULT_DIR_FD") == "11"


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


def test_real_binary_smoke_if_configured():
    binary = os.environ.get(ECC_PLACEOPT_BINARY_ENV, "").strip()
    if not binary or not Path(binary).is_file():
        pytest.skip("ECC_PLACEOPT_BINARY not set")
    probe = env_probe.probe_ecc_placeopt()
    assert probe.status == env_probe.PASS
    assert probe.required is True
    version = tool_versions.placeopt_version()
    assert version != tool_versions.NOT_INSTALLED
    assert version.split(".")[0].isdigit()
    assert f"v{version}" in probe.detail
