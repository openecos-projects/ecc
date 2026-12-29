"""Tests for standalone C++20 ecc-placeopt integration."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.data import SkippableStepEnum, StateEnum, StepEnum, ToolName
from chipcompiler.tools.ecc_placeopt import (
    ECC_PLACEOPT_BINARY_ENV,
    build_placeopt_argv,
    build_step,
    build_step_config,
    build_step_space,
    placeopt_cmd_manifest_path,
    placeopt_macro_ppa_path,
    placeopt_staging_def,
    placeopt_telemetry_path,
    run_step,
)
from chipcompiler.tools.ecc_placeopt.metrics import build_step_metrics, parse_telemetry_json
from chipcompiler.utility import JsonReadError

from ._helpers import _make_executable, _make_workspace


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
        "chipcompiler.tools.ecc.execution.database.publish_reused_geometry",
        lambda *_a, **_k: False,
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
