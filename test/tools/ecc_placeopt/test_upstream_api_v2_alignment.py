"""Tests locking alignment with ecc-placeopt API v2 (ee4fe2c5 / ecc-tools 1f421792)."""

import json
import os
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.runtime.protocol.invocation import InvocationReport
from chipcompiler.runtime.spi.tool import ExtractionContext
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools.ecc_placeopt.adapter import PlaceOptToolAdapter
from chipcompiler.tools.ecc_placeopt.config import write_step_config
from chipcompiler.tools.ecc_placeopt.extractor import (
    PlaceOptDiagnosticExtractor,
    load_placeopt_local_rules,
)
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.scenarios import ScenarioInputs
from chipcompiler.tools.ecc_placeopt.telemetry import (
    parse_telemetry_file,
    validate_step_completion_gate,
)
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities, probe_capabilities
from test.tools.ecc_placeopt._managed import gpu_failure, result_report


def test_probe_capabilities_parses_upstream_v2_build_manifest(tmp_path: Path):
    prefix = tmp_path / "ecc-placeopt"
    binary = prefix / "bin" / "ecc-placeopt"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\necho 'ecc-placeopt 0.1.0'\n", encoding="utf-8")
    binary.chmod(0o755)
    manifest = prefix / "share" / "ecc-placeopt" / "build-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "version": "0.1.0",
                "profile": "cpu-ista",
                "ecc_tools_commit": "1f4217925f829fd5d23406c39706b8dce932943c",
                "ecc_tools_placeopt_api_version": 2,
                "opensta_linked": False,
                "timing_backend_capabilities": ["ista_inc"],
                "cuda_enabled": False,
            }
        ),
        encoding="utf-8",
    )

    caps = probe_capabilities(binary)
    assert caps.version == "0.1.0"
    assert caps.profile == "cpu-ista"
    assert caps.sta_backends == ("ista_inc",)
    assert caps.opensta_linked is False
    assert caps.cuda_enabled is False
    assert caps.ecc_tools_placeopt_api_version == 2
    assert caps.supports_clock_policy is True
    assert caps.supports_progress_jsonl is True


def test_invocation_plan_emits_strict_captbl_and_progress_jsonl(
    workspace, make_step, tmp_path: Path
):
    step = make_step(StepEnum.ROUTING.value)
    cfg = write_step_config(workspace, step)
    captbl = tmp_path / "late.captbl"
    captbl.write_text("# captbl\n", encoding="utf-8")
    caps = PlaceOptCapabilities(
        version="0.1.0",
        supports_clock_policy=True,
        supports_progress_jsonl=True,
        ecc_tools_placeopt_api_version=2,
    )
    scenarios = ScenarioInputs(
        late_captbl=captbl,
        rc_provenance={"late": {"mode": "captbl"}, "allow_rc_fallback": False},
    )

    plan = build_invocation_plan(
        workspace,
        step,
        binary="/usr/bin/ecc-placeopt",
        placement_config=cfg,
        optimization_config=cfg.with_name("optimization.json"),
        scenarios=scenarios,
        capabilities=caps,
    )
    assert plan.progress_jsonl_path is not None
    assert "--progress-jsonl" in plan.argv
    assert str(plan.progress_jsonl_path) in plan.argv
    idx = plan.argv.index("--strict-captbl")
    assert plan.argv[idx + 1] == "1"


def test_gpu_retry_accepts_dotted_native_rule_id(tool: PlaceOptToolAdapter, request_data, managed):
    calls = []

    def invoke(spec):
        calls.append(spec)
        if spec.backend == "gpu":
            return gpu_failure(
                spec,
                solver_started=False,
                observations=[
                    {
                        "rule_id": "placeopt.gpu.init_failure",
                        "rule_version": 1,
                        "severity": "error",
                        "summary": "CUDA init",
                    }
                ],
            )
        return result_report(spec, code=0)

    managed.invoke.side_effect = invoke
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "ok"
    assert [spec.backend for spec in calls] == ["gpu", "cpu"]


def test_gpu_retry_blocked_when_nonempty_output_exists(
    tool: PlaceOptToolAdapter, request_data, managed
):
    def invoke(spec):
        (spec.cwd / "out.def").write_text("DESIGN gcd ;\nEND DESIGN\n", encoding="utf-8")
        return gpu_failure(
            spec,
            solver_started=False,
            observations=[
                {
                    "rule_id": "placeopt.gpu.init_failure",
                    "rule_version": 1,
                    "severity": "error",
                    "summary": "late init",
                }
            ],
        )

    managed.invoke.side_effect = invoke
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "failed"
    managed.invoke.assert_called_once()


def test_extractor_skips_run_summary_and_maps_all_native_v2_rules(tmp_path: Path):
    rules = load_placeopt_local_rules()
    expected_rules = {
        "placeopt.run.summary",
        "placeopt.runtime.cancelled",
        "placeopt.cli.invalid_argument",
        "placeopt.gpu.init_failure",
        "placeopt.gpu.oom",
        "placeopt.timing.missing_min_corner",
        "placeopt.rc.captbl_load_error",
        "placeopt.placement.infeasible",
        "placeopt.placement.illegal",
        "placeopt.routing.incomplete",
        "placeopt.runtime.error",
    }
    assert expected_rules <= set(rules)

    extractor = PlaceOptDiagnosticExtractor()
    ctx = ExtractionContext(
        step_id="placement",
        attempt_id="a1",
        tool_id="placeopt",
        tool_version="0.1.0",
        adapter="ecc_placeopt",
        local_rules=rules,
    )
    summary_only = extractor.extract(
        {"observations": [{"rule_id": "placeopt.run.summary", "summary": "done"}]},
        ctx,
    )
    assert summary_only == ()

    oom = extractor.extract({"stderr": "RuntimeError: CUDA out of memory"}, ctx)
    assert len(oom) == 1
    assert oom[0].rule_id == "placeopt.gpu.oom"
    assert oom[0].canonical_code == "resource.gpu_oom"

    log = tmp_path / "err.log"
    log.write_text("", encoding="utf-8")
    inv = InvocationReport(
        step_id="placement",
        tool_id="placeopt",
        tool_version="0.1.0",
        attempt_id="a1",
        invocation_id="inv_01",
        raw_returncode=2,
        signal_number=None,
        signal_name=None,
        timed_out=False,
        duration_sec=0.1,
        stdout_log_path=log,
        stderr_log_path=log,
        termination_record_path=log,
        raw_crash_fact=None,
        repro_manifest_path=None,
        tool_result_status="failed",
        tool_result={
            "observations": [
                {"rule_id": "placeopt.run.summary", "summary": "summary"},
                {"rule_id": "placeopt.cli.invalid_argument", "summary": "unknown --bogus"},
            ]
        },
        termination_record={},
    )
    findings = extractor.extract(inv, ctx)
    assert len(findings) == 1
    assert findings[0].rule_id == "placeopt.cli.invalid_argument"
    assert findings[0].canonical_code == "config.invalid_parameter"


def test_telemetry_parses_v2_fields_and_rejects_ok_false_or_cancelled(tmp_path: Path):
    base = {
        "design_name": "gcd",
        "ok": True,
        "completed": True,
        "failure_reason": "",
        "stopped_after": "legalize",
        "total_wall_ms": 123.5,
        "terminal_stage": "legalize",
        "executed_gp": True,
        "invoked_icts": False,
        "legal": True,
        "legal_violations": 0,
        "sta_backend": "ista_inc",
        "rc_provenance": {"late": {"mode": "captbl"}},
        "metrics_stage": "post_legalize",
        "min_corner_active": True,
        "cancelled": False,
        "clock_tree_exported": False,
        "clock_tree_out_dir": "",
        "stages": [],
    }
    p = tmp_path / "telemetry.json"
    p.write_text(json.dumps(base), encoding="utf-8")
    parsed = parse_telemetry_file(p)
    assert parsed.design_name == "gcd"
    assert parsed.ok is True
    assert parsed.sta_backend == "ista_inc"
    assert parsed.min_corner_active is True
    assert validate_step_completion_gate(StepEnum.PLACEMENT.value, parsed) == []

    assert validate_step_completion_gate(StepEnum.PLACEMENT.value, replace(parsed, ok=False))
    assert validate_step_completion_gate(StepEnum.PLACEMENT.value, replace(parsed, cancelled=True))


def test_live_staged_binary_unknown_flag_exits_2_with_tool_result_fd(
    tool: PlaceOptToolAdapter, tmp_path: Path
):
    staged = Path(
        os.environ.get(
            "ECC_PLACEOPT_STAGED_BINARY",
            "/nfs/home/huangzengrong/ecos_repos/_placeopt_worktrees/_installed/ecc-placeopt/bin/ecc-placeopt",
        )
    )
    if not staged.is_file():
        return
    staging = tmp_path / "run"
    result_path = staging / "result" / "tool-result.v1.json"
    prepared = tool.prepare(
        {
            "staging_dir": staging,
            "attempt_id": "live_smoke_01",
            "step_id": "placement",
            "backend": "cpu",
            "tool_version": "0.1.0",
            "argv": (str(staged), "--unknown-smoke-flag", "1"),
            "tool_result_path": result_path,
            "log_dir": tmp_path / "logs",
        },
        {},
    )
    report = tool.execute(prepared, ProcessManagedToolRunner(stdin_devnull=True))
    assert report.status == "failed"
    assert len(report.invocations) == 1
    inv = report.invocations[0]
    assert inv.raw_returncode == 2
    assert inv.tool_result_status == "failed"
    assert inv.tool_result is not None
    assert inv.tool_result.get("tool_id") == "placeopt"
    assert any(
        d.get("producer", {}).get("rule_id") == "placeopt.cli.invalid_argument"
        and d.get("code") == "config.invalid_parameter"
        for d in report.diagnostics
    )


def test_telemetry_parses_native_rc_provenance_strings_and_stage_stop(tmp_path: Path):
    base = {
        "design_name": "gcd",
        "ok": True,
        "completed": False,
        "stopped_after": "legalize",
        "terminal_stage": "legalize",
        "executed_gp": True,
        "invoked_icts": False,
        "legal": True,
        "legal_violations": 0,
        "sta_backend": "ista_inc",
        "rc_provenance": "captbl_3d+early_captbl_3d_early_res",
        "stages": [],
    }
    p = tmp_path / "telemetry.json"
    p.write_text(json.dumps(base), encoding="utf-8")
    parsed = parse_telemetry_file(p)
    assert parsed.rc_provenance == {
        "raw": "captbl_3d+early_captbl_3d_early_res",
        "late": {"mode": "captbl"},
        "early": {"mode": "early_res_captbl"},
    }
    assert validate_step_completion_gate(StepEnum.PLACEMENT.value, parsed) == []

    p.write_text(json.dumps(base | {"rc_provenance": "tech_lef_fallback"}), encoding="utf-8")
    fallback = parse_telemetry_file(p)
    assert validate_step_completion_gate(StepEnum.PLACEMENT.value, fallback) == [
        "Unauthorized RC fallback"
    ]

    p.write_text(json.dumps(base | {"rc_provenance": "tech_lef_or_default"}), encoding="utf-8")
    lef = parse_telemetry_file(p)
    assert lef.rc_provenance["late"]["mode"] == "lef_rc"
    assert lef.rc_provenance["early"]["mode"] == "lef_rc"


def test_cts_plan_passes_clock_tree_out_dir_and_publishes_binary_files_and_progress(
    workspace, make_step, db_engine, monkeypatch
):
    from chipcompiler.tools.ecc import runner as ecc_runner
    from chipcompiler.tools.ecc_placeopt import artifacts
    from chipcompiler.tools.geometry import (
        CORE_FILES,
        INSTANCING_COUNTS,
        INSTANCING_FILES,
        validate_manifest,
    )

    step = make_step(StepEnum.CTS.value)
    cfg = write_step_config(workspace, step)
    caps = PlaceOptCapabilities(
        version="0.1.0",
        supports_clock_policy=True,
        supports_progress_jsonl=True,
        ecc_tools_placeopt_api_version=2,
    )
    plan = build_invocation_plan(
        workspace,
        step,
        binary="/usr/bin/ecc-placeopt",
        placement_config=cfg,
        optimization_config=cfg.with_name("optimization.json"),
        scenarios=ScenarioInputs(),
        capabilities=caps,
    )
    assert plan.clock_tree_out_dir is not None
    assert "--clock-tree-out-dir" in plan.argv
    assert str(plan.clock_tree_out_dir) in plan.argv

    # Simulate native outputs + geometry manifest created by reload_and_publish_step_artifacts
    plan.scratch_dir.mkdir(parents=True, exist_ok=True)
    plan.raw_output_def.write_text("DESIGN core ;\nEND DESIGN\n", encoding="utf-8")
    plan.raw_output_verilog.write_text("module core; endmodule\n", encoding="utf-8")
    plan.telemetry_path.write_text(
        json.dumps(
            {
                "ok": True,
                "completed": False,
                "stopped_after": "post_cts",
                "terminal_stage": "post_cts",
                "invoked_icts": True,
                "legal": True,
                "legal_violations": 0,
                "rc_provenance": "tech_lef_or_default",
                "clock_tree_exported": True,
                "clock_tree_out_dir": str(plan.clock_tree_out_dir),
                "stages": [],
            }
        ),
        encoding="utf-8",
    )
    assert plan.progress_jsonl_path is not None
    plan.progress_jsonl_path.write_text('{"seq":1,"stage":"cts","event_kind":"stage_start"}\n')
    plan.clock_tree_out_dir.mkdir(parents=True, exist_ok=True)
    for part in ("meta", "nodes", "edges", "timing", "strings"):
        ct_file = plan.clock_tree_out_dir / f"geometry.clock_tree.{part}.bin"
        ct_file.write_bytes(b"CT" + part.encode())

    def fake_save_data(
        *,
        workspace,
        step,
        ecc_module,
        feature_step=False,
        clock_tree_graph=None,
        skip_clock_tree=False,
    ):
        assert clock_tree_graph is None
        assert skip_clock_tree is True
        geom = step.output.geometry
        epoch = geom / "epochs" / "1"
        epoch.mkdir(parents=True, exist_ok=True)
        lines = [
            "schema_version=2",
            "active_epoch=1",
            "shape_count=0",
            "owner_count=0",
            "payload_size=0",
            *(f"{count_key}=0" for count_key in INSTANCING_COUNTS),
        ]
        for key in (*CORE_FILES, *INSTANCING_FILES, "grids"):
            f = epoch / f"geometry.{key}.bin"
            f.write_bytes(b"data")
            lines.append(f"{key}=epochs/1/{f.name}")
        step.output.geometry_manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True

    monkeypatch.setattr(ecc_runner, "save_data", fake_save_data)
    workspace.parameters.data["run_analysis"] = False
    from chipcompiler.runtime.spi.tool import StepReport

    report = StepReport(step.name, "att1", "placeopt", "ok")
    assert artifacts.publish_outputs(workspace, step, None, plan, report, "0.1.0") is True
    assert (step.directory / "analysis" / "progress.jsonl").is_file()
    fields = validate_manifest(step.output.geometry_manifest)
    assert fields["clock_tree_schema_version"] == "1"
    for part in ("meta", "nodes", "edges", "timing", "strings"):
        rel = fields[f"clock_tree_{part}"]
        published = step.output.geometry / rel
        assert published.read_bytes() == b"CT" + part.encode()


def test_step_config_strips_untouched_profile_and_legacy_keys(workspace, step):
    cfg_path = write_step_config(workspace, step)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    for key in (
        "sizing_parameterization",
        "timing_surrogate_mode",
        "buffering_candidate_strategy",
        "buffering_continuous_steps",
        "diff_sizing_continuous_steps",
        "flow_kind",
    ):
        assert key not in data
    assert data["l_shape_use_ggr_topology"] == 0
    assert data["l_shape_capacity_al_enable"] == 0
    workspace.parameters.data["place.timing_surrogate_mode"] = "auto"
    cfg_path = write_step_config(workspace, step)
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["timing_surrogate_mode"] == "lut_only"
