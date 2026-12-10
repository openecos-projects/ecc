import json
from types import SimpleNamespace

from chipcompiler.data import (
    AnalysisPaths,
    EccAnalysis,
    EccStep,
    OriginDesign,
    Parameters,
    StepEnum,
    StepMetrics,
    Workspace,
)
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.yosys import builder as yosys_builder


def test_sta_timing_issues_caps_issues_and_dominant_stages_compactly(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    output_path = tmp_path / "sta" / "analysis" / "sta_timing_issues.json"
    output_path.parent.mkdir(parents=True)
    step = EccStep(
        name=StepEnum.STA.value,
        directory=tmp_path / "sta",
        analysis=EccAnalysis(sta_timing_issues=output_path),
    )

    stages = [
        {"pin": f"u_{idx}:Y", "incremental_delay_ns": float(idx) * 0.01} for idx in range(15)
    ]
    paths = [
        {
            "path_id": idx,
            "analysis_type": "setup",
            "path_group": "clk",
            "start_point": f"src_{idx}",
            "end_point": f"dst_{idx}",
            "launch_clock": "clk",
            "capture_clock": "clk",
            "check_type": "setup",
            "slack_ns": -1.0 + idx * 0.001,
            "stages": stages,
        }
        for idx in range(550)
    ]
    artifact = SimpleNamespace(
        corner="ss_100c",
        path=tmp_path / "sta" / "feature" / "ss_100c" / "timing_paths.json",
        paths=paths,
    )

    assert (
        ecc_metrics._save_sta_timing_issues(
            workspace=workspace,
            step=step,
            timing_artifacts=[artifact],
            expected_paths=[("ss_100c", artifact.path)],
        )
        is True
    )
    raw_text = output_path.read_text(encoding="utf-8")
    assert "\n" not in raw_text.strip()
    payload = json.loads(raw_text)
    assert payload["total_issue_count"] == 550
    assert payload["issues_truncated"] is True
    assert len(payload["issues"]) == ecc_metrics.STA_TIMING_ISSUES_MAX_COUNT
    first_issue = payload["issues"][0]
    assert first_issue["total_stage_count"] == 15
    assert first_issue["stages_truncated"] is True
    assert len(first_issue["dominant_stages"]) == ecc_metrics.STA_TIMING_DOMINANT_STAGES_MAX_COUNT
    assert first_issue["dominant_stages"][0]["pin"] == "u_14:Y"


def test_save_step_metrics_builds_qor_metrics_payload_once(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    analysis_dir = tmp_path / "lvs" / "analysis"
    analysis_dir.mkdir(parents=True)
    step = EccStep(
        name=StepEnum.LVS.value,
        directory=tmp_path / "lvs",
        analysis=AnalysisPaths(
            dir=analysis_dir,
            metrics=analysis_dir / "qor_metrics.json",
            qor_metrics=analysis_dir / "qor_metrics.json",
            qor_summary=analysis_dir / "qor_summary.json",
            qor_hotspots=analysis_dir / "qor_hotspots.json",
        ),
    )
    calls = 0
    original = ecc_metrics.build_qor_metrics_payload

    def counting_builder(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(ecc_metrics, "build_qor_metrics_payload", counting_builder)
    saved = ecc_metrics.save_step_metrics(workspace, step, StepMetrics(data={"lvs_count": 0}))
    assert saved is True
    assert calls == 1


def test_yosys_global_var_keeps_timing_cell_rpt_separate_from_stat_json(tmp_path):
    rtl = tmp_path / "top.v"
    rtl.write_text("module top; endmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="top", top_module="top"),
        parameters=Parameters(data={"frequency_max": 100}),
    )
    step = yosys_builder.build_step(
        workspace=workspace, step_name="synthesis", input_def="", input_verilog=rtl
    )
    yosys_builder.build_step_space(step)

    tcl_text = yosys_builder.generate_global_var_tcl(workspace, step)
    assert "synthesis_timing_cells.rpt" in tcl_text
    assert "set generic_stat_json " in tcl_text
    assert "set timing_cell_stat_rpt " in tcl_text
    generic_line = next(line for line in tcl_text.splitlines() if "set generic_stat_json " in line)
    timing_line = next(
        line for line in tcl_text.splitlines() if "set timing_cell_stat_rpt " in line
    )
    assert generic_line.split(" ", 2)[2] != timing_line.split(" ", 2)[2]
