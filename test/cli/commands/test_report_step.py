import io
import json
import os
import sys

import pytest

from chipcompiler.cli import main as cli_main
from test.flow_fixture import current_flow_document, step_fields

FLOORPLAN_STEP_JSON = {
    "run": {"state": "Success", "runtime_seconds": 1.757, "peak_memory_mb": 143.227},
    "constraints": {"sdc": {"availability": "available", "sha256": "abc123", "size_bytes": 253}},
}

FLOORPLAN_DB_JSON = {
    "Design Information": {"design_name": "gcd", "eda_tool": "ecc"},
    "Design Statis": {"num_instances": 454, "num_nets": 368},
}

FLOORPLAN_QOR_METRICS = {
    "schema_version": 3,
    "analysis_revision": "quality-gates-v4",
    "tool": "ecc",
    "step": "floorplan",
    "design": "gcd",
    "status": "success",
    "metrics": [
        {
            "id": "core_area",
            "display_name": "Core Area",
            "value": 1971.2,
            "unit": "um^2",
            "category": "area_cost",
            "direction": "lower_is_better",
            "project_role": "trend",
            "rating": {"gate": False, "score": True, "trend": True},
            "source": {
                "kind": "feature",
                "path": "feature/Floorplan.db.json",
                "selector": "/Design Layout/core_area",
            },
        },
        {
            "id": "num_instances",
            "display_name": "Instance Count",
            "value": "454",
            "unit": "count",
            "category": "area_cost",
            "direction": "lower_is_better",
            "project_role": "trend",
            "rating": {"gate": False, "score": True, "trend": True},
            "source": {
                "kind": "feature",
                "path": "feature/Floorplan.db.json",
                "selector": "/Design Statis/num_instances",
            },
        },
    ],
}

FLOORPLAN_QOR_SUMMARY = {
    "schema_version": 4,
    "analysis_revision": "quality-gates-v4",
    "tool": "ecc",
    "step": "floorplan",
    "design": "gcd",
    "analysis_status": "valid",
    "quality_status": "pass",
    "metric_count": 2,
    "dimensions": {"area_cost": {"metric_count": 2}},
    "gates": [],
    "missing_metrics": [],
    "metrics_file": "qor_metrics.json",
}

FLOORPLAN_CHECKLIST = {
    "schema_version": 3,
    "kind": "signoff_checklist",
    "checker_revision": "signoff-v1",
    "generated_at": "2026-09-03T14:55:19.720359Z",
    "status": "ready",
    "summary": {"passed": 1, "blocked": 0, "attention": 0, "unavailable": 0},
    "checklist": [
        {
            "id": "artifact.floorplan.def",
            "step": "floorplan",
            "category": "artifact",
            "owner": "checklist",
            "policy": "block",
            "state": "pass",
            "blocked": False,
            "title": "Floorplan DEF",
            "summary": "Current output is present and non-empty.",
            "source": {"kind": "output", "path": "floorplan_ecc/output/gcd_Floorplan.def.gz"},
            "evidence": [{"kind": "output", "path": "floorplan_ecc/output/gcd_Floorplan.def.gz"}],
        }
    ],
}

DRC_QOR_SUMMARY = {
    "schema_version": 4,
    "analysis_revision": "quality-gates-v4",
    "tool": "ecc",
    "step": "drc",
    "design": "gcd",
    "analysis_status": "valid",
    "quality_status": "blocked",
    "metric_count": 1,
    "dimensions": {},
    "gates": [
        {
            "id": "qor.drc.clean",
            "title": "Final DRC clean",
            "state": "failed",
            "blocking": True,
            "metrics": [{"id": "drc_count", "actual": 336, "operator": "==", "expected": 0}],
            "evidence": [],
        }
    ],
    "missing_metrics": [],
    "metrics_file": "qor_metrics.json",
}

DRC_CHECKLIST = {
    "schema_version": 3,
    "kind": "signoff_checklist",
    "checker_revision": "signoff-v1",
    "generated_at": "2026-09-03T14:55:19.720359Z",
    "status": "blocked",
    "summary": {"passed": 0, "blocked": 1, "attention": 0, "unavailable": 0},
    "checklist": [
        {
            "id": "quality.drc.clean",
            "step": "drc",
            "category": "quality_gate",
            "owner": "qor",
            "policy": "block",
            "state": "failed",
            "blocked": True,
            "title": "Final DRC clean",
            "summary": "drc_count=336 (required == 0)",
            "source": {
                "kind": "qor_gate",
                "path": "drc_ecc/analysis/qor_summary.json",
                "gate_id": "qor.drc.clean",
            },
            "evidence": [],
        }
    ],
}

FLOW_STEPS = [
    {
        "name": "floorplan",
        "tool": "ecc",
        "state": "Success",
        "runtime": "0:0:1",
        "peak memory (mb)": 143.227,
        **step_fields("floorplan", "ecc"),
    },
    {
        "name": "timing_optimization",
        "tool": "sizer",
        "state": "Success",
        "runtime": "0:0:9",
        "peak memory (mb)": 2.305,
        **step_fields("timing_optimization", "sizer"),
    },
]


def _write(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(payload, f)


def create_step_workspace(tmp_path, *, with_drc=True, with_home_checklist=False):
    """Minimal completed-workspace fixture shaped like a real run output."""
    ws = str(tmp_path / "ws")
    _write(os.path.join(ws, "home", "flow.json"), {"schema_version": 3, "steps": FLOW_STEPS})

    floorplan_dir = os.path.join(ws, "floorplan_ecc")
    _write(os.path.join(floorplan_dir, "feature", "Floorplan.step.json"), FLOORPLAN_STEP_JSON)
    _write(os.path.join(floorplan_dir, "feature", "Floorplan.db.json"), FLOORPLAN_DB_JSON)
    _write(os.path.join(floorplan_dir, "analysis", "qor_metrics.json"), FLOORPLAN_QOR_METRICS)
    _write(os.path.join(floorplan_dir, "analysis", "qor_summary.json"), FLOORPLAN_QOR_SUMMARY)
    _write(os.path.join(floorplan_dir, "checklist.json"), FLOORPLAN_CHECKLIST)

    sizer_dir = os.path.join(ws, "timing_optimization_sizer")
    _write(
        os.path.join(sizer_dir, "feature", "timing_optimization.step.json"),
        {"run": {"state": "Success", "runtime_seconds": 9.151, "peak_memory_mb": 2.305}},
    )

    if with_drc:
        drc_dir = os.path.join(ws, "drc_ecc")
        _write(
            os.path.join(drc_dir, "analysis", "qor_metrics.json"),
            {
                "schema_version": 3,
                "metrics": [
                    {
                        "id": "drc_count",
                        "display_name": "DRC Count",
                        "value": 336,
                        "unit": "count",
                        "category": "clock_robustness_dfm",
                        "direction": "lower_is_better",
                        "project_role": "gate",
                        "rating": {"gate": True, "score": True, "trend": False},
                        "source": {
                            "kind": "feature",
                            "path": "feature/drc.step.json",
                            "selector": "/drc/number",
                        },
                    }
                ],
            },
        )
        _write(os.path.join(drc_dir, "analysis", "qor_summary.json"), DRC_QOR_SUMMARY)
        _write(os.path.join(drc_dir, "checklist.json"), DRC_CHECKLIST)

    if with_home_checklist:
        _write(
            os.path.join(ws, "home", "checklist.json"),
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "status": "blocked",
                "summary": {"passed": 0, "blocked": 99, "attention": 0, "unavailable": 0},
                "checklist": [
                    FLOORPLAN_CHECKLIST["checklist"][0],
                    DRC_CHECKLIST["checklist"][0],
                    {
                        "id": "flow.workspace.completed",
                        "step": "workspace",
                        "category": "flow",
                        "policy": "block",
                        "state": "pass",
                        "blocked": False,
                        "title": "Flow completed",
                        "summary": "",
                    },
                ],
            },
        )
    return ws


def run_step(args, capsys, plain_records):
    rc = cli_main.run(args)
    return rc, plain_records(capsys.readouterr().out)


def step_args(tmp_path, *args, workspace="ws"):
    """`report step` argv selecting a managed workspace of tmp_path."""
    return ["report", "step", "--project", str(tmp_path), "--workspace", workspace, *args]


class TestStepOverview:
    def test_overview_includes_every_rtl2gds_step(self, tmp_path, capsys, plain_records):
        from chipcompiler.data import DEFAULT_SKIP_STEPS
        from chipcompiler.rtl2gds.builder import build_rtl2gds_flow

        ws = str(tmp_path / "ws")
        _write(
            os.path.join(ws, "home", "flow.json"),
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": step.value,
                        "tool": tool,
                        "state": state.value,
                        **step_fields(step.value, tool),
                    }
                    for step, tool, state in build_rtl2gds_flow(skip=DEFAULT_SKIP_STEPS)
                ],
            },
        )

        rc, records = run_step(step_args(tmp_path, "--plain"), capsys, plain_records)

        assert rc == 0
        assert [record["step"] for record in records[1:]] == [
            "synthesis",
            "pre_floorplan",
            "macro_placement",
            "post_floorplan",
            "preplace",
            "placement",
            "diff_sizing",
            "cts",
            "legalization",
            "timing_optimization",
            "routing",
            "filler",
            "lvs",
            "drc",
            "antenna_check",
            "post_route_lec",
            "rcx",
            "sta",
            "power_analysis",
            "emir",
            "harden",
        ]

    def test_overview_records(self, tmp_path, capsys, plain_records):
        ws = create_step_workspace(tmp_path)

        rc, records = run_step(step_args(tmp_path, "--plain"), capsys, plain_records)

        assert rc == 0
        # --plain renders values as strings and omits None-valued keys
        assert records == [
            {
                "report": "step",
                "view": "overview",
                "workspace": ws,
                "steps": "3",
                "inspect": f"ecc report step <step> --project {tmp_path} --workspace ws",
            },
            {
                "step": "floorplan",
                "tool": "ecc",
                "status": "success",
                "runtime": "0:0:1",
                "peak_memory_mb": "143.227",
                "metrics": "2",
                "quality": "pass",
                "checklist": "ready",
                "blocked": "0",
                "inspect": f"ecc report step floorplan --project {tmp_path} --workspace ws",
            },
            {
                "step": "timing_optimization",
                "tool": "sizer",
                "status": "success",
                "runtime": "0:0:9",
                "peak_memory_mb": "2.305",
                "blocked": "0",
                "inspect": (
                    f"ecc report step timing_optimization --project {tmp_path} --workspace ws"
                ),
            },
            {
                "step": "drc",
                "tool": "ecc",
                "status": "unknown",
                "metrics": "1",
                "quality": "blocked",
                "checklist": "blocked",
                "blocked": "1",
                "inspect": f"ecc report step drc --project {tmp_path} --workspace ws",
            },
        ]

    def test_overview_without_steps(self, tmp_path, capsys, plain_records):
        ws = str(tmp_path / "empty")
        os.makedirs(ws)

        rc, records = run_step(
            step_args(tmp_path, "--plain", workspace="empty"), capsys, plain_records
        )

        assert rc == 0
        assert records == [
            {
                "report": "step",
                "view": "overview",
                "workspace": ws,
                "steps": "0",
                "inspect": f"ecc report step <step> --project {tmp_path} --workspace empty",
                "step_status": "no_steps",
                "run": f"ecc run --project {tmp_path} --workspace empty",
            }
        ]

    def test_overview_text(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path)

        rc = cli_main.run(step_args(tmp_path))
        out = capsys.readouterr().out

        assert rc == 0
        assert "peak MB" in out
        assert "143.227" in out
        assert "floorplan" in out
        assert "timing_optimization" in out
        assert "blocked (1 blocked)" in out


def _sta_workspace(tmp_path, state):
    ws = tmp_path / "ws"
    step = ws / "sta_ecc"
    record = {"name": "sta", "tool": "ecc", "state": state}
    _write(ws / "home/flow.json", current_flow_document([record]))
    _write(step / "feature/sta.step.json", {"run": {"state": "Success"}})
    _write(step / "feature/sta.db.json", {"cells": 42})
    _write(step / "analysis/qor_metrics.json", {"metrics": [{"id": "setup_wns", "value": -1}]})
    _write(step / "analysis/qor_summary.json", {"metric_count": 1, "quality_status": "blocked"})
    _write(
        step / "checklist.json",
        {"status": "blocked", "summary": {"blocked": 1}, "checklist": [{"step": "sta"}]},
    )
    return step


@pytest.mark.parametrize("state", ["Unstart", "Pending", "Ongoing", "Skipped"])
def test_sta_without_current_results_hides_existing_files(tmp_path, capsys, plain_records, state):
    _sta_workspace(tmp_path, state)
    rc, (_, overview) = run_step(step_args(tmp_path, "--plain"), capsys, plain_records)
    assert rc == 0
    assert overview["status"] == state.lower()
    assert overview["blocked"] == "0"
    assert not {"metrics", "quality", "checklist"}.intersection(overview)

    rc, (head, *sections) = run_step(step_args(tmp_path, "sta", "--plain"), capsys, plain_records)
    assert rc == 0
    assert head["status"] == state.lower()
    assert sections == [
        {"step": "sta", "section": section, "section_status": "unavailable"}
        for section in ("feature", "analysis", "checklist")
    ]


@pytest.mark.parametrize("state", ["Incomplete", "Invalid"])
def test_failed_sta_only_shows_its_own_diagnostics(tmp_path, capsys, plain_records, state):
    step = _sta_workspace(tmp_path, state)
    _write(step.parent / "home/checklist.json", {"checklist": [{"step": "sta", "state": "pass"}]})
    args = step_args(tmp_path, "sta", "--plain")
    rc, records = run_step(args, capsys, plain_records)
    assert rc == 0
    assert {r["section"] for r in records if "kind" in r} == {"feature", "analysis", "checklist"}
    assert any(r.get("source") == "step" and r["blocked"] == "1" for r in records)

    (step / "checklist.json").unlink()
    rc, records = run_step(args, capsys, plain_records)
    assert rc == 0
    assert [r for r in records if r.get("section") == "checklist"] == [
        {"step": "sta", "section": "checklist", "section_status": "unavailable"}
    ]


def test_recovered_sta_cannot_reuse_home_checklist_from_success(tmp_path, capsys, plain_records):
    from chipcompiler.engine.interrupted_run import recover_interrupted_run

    step = _sta_workspace(tmp_path, "Success")
    ws = step.parent
    (step / "checklist.json").unlink()
    _write(ws / "home/checklist.json", {"checklist": [{"step": "sta", "state": "pass"}]})
    args = step_args(tmp_path, "sta", "--section", "checklist", "--plain")
    rc, (_, summary, _) = run_step(args, capsys, plain_records)
    assert rc == 0 and summary["source"] == "home"

    record = {"name": "sta", "tool": "ecc", "state": "Ongoing"}
    _write(ws / "home/flow.json", current_flow_document([record]))
    assert recover_interrupted_run(ws, run_id=None, allow_markerless=True) == ("sta",)
    rc, (head, section) = run_step(args, capsys, plain_records)
    assert rc == 0 and head["status"] == "incomplete"
    assert section == {"step": "sta", "section": "checklist", "section_status": "unavailable"}


class TestStepDetail:
    def test_detail_feature_section(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path)

        rc, records = run_step(
            step_args(tmp_path, "floorplan", "--section", "feature", "--plain"),
            capsys,
            plain_records,
        )

        assert rc == 0
        head, *section = records
        assert head["view"] == "detail"
        assert head["step"] == "floorplan"
        assert head["step_name"] == "floorplan"
        assert head["sections"] == '["feature"]'
        assert section == [
            {
                "step": "floorplan",
                "section": "feature",
                "kind": kind,
                "key": key,
                "value": value,
                "source": f"floorplan_ecc/feature/Floorplan.{suffix}.json",
            }
            for suffix, kind, key, value in [
                ("step", "run", "run.peak_memory_mb", "143.227"),
                ("step", "run", "run.runtime_seconds", "1.757"),
                ("step", "run", "run.state", "Success"),
                ("step", "constraint", "constraints.sdc.availability", "available"),
                ("step", "constraint", "constraints.sdc.sha256", "abc123"),
                ("step", "constraint", "constraints.sdc.size_bytes", "253"),
                ("db", "stat", "Design Information.design_name", "gcd"),
                ("db", "stat", "Design Information.eda_tool", "ecc"),
                ("db", "stat", "Design Statis.num_instances", "454"),
                ("db", "stat", "Design Statis.num_nets", "368"),
            ]
        ]

    def test_detail_analysis_section_with_gate(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path)

        rc, records = run_step(
            step_args(tmp_path, "drc", "--section", "analysis", "--plain"), capsys, plain_records
        )

        assert rc == 0
        head, summary, metric, gate = records
        assert head["sections"] == '["analysis"]'
        assert summary == {
            "step": "drc",
            "section": "analysis",
            "kind": "summary",
            "quality_status": "blocked",
            "analysis_status": "valid",
            "metric_count": "1",
            "dimensions": "{}",
            "missing_metrics": "[]",
            "analysis_revision": "quality-gates-v4",
        }
        assert metric == {
            "step": "drc",
            "section": "analysis",
            "kind": "metric",
            "metric": "drc_count",
            "label": "DRC Count",
            "value": "336",
            "unit": "count",
            "category": "clock_robustness_dfm",
            "direction": "lower_is_better",
            "role": "gate",
            "gate": "true",
            "score": "true",
            "source": "drc_ecc/feature/drc.step.json#/drc/number",
        }
        assert gate == {
            "step": "drc",
            "section": "analysis",
            "kind": "gate",
            "gate": "qor.drc.clean",
            "title": "Final DRC clean",
            "state": "failed",
            "blocking": "true",
            "checks": '[{"metric": "drc_count", "actual": 336, "operator": "==", "expected": 0}]',
        }

    def test_detail_checklist_from_step_file(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path)

        rc, records = run_step(
            step_args(tmp_path, "floorplan", "--section", "checklist", "--plain"),
            capsys,
            plain_records,
        )

        assert rc == 0
        head, summary, item = records
        assert summary == {
            "step": "floorplan",
            "section": "checklist",
            "kind": "summary",
            "checklist_status": "ready",
            "source": "step",
            "passed": "1",
            "blocked": "0",
            "attention": "0",
            "unavailable": "0",
        }
        assert item == {
            "step": "floorplan",
            "section": "checklist",
            "kind": "item",
            "id": "artifact.floorplan.def",
            "category": "artifact",
            "title": "Floorplan DEF",
            "state": "pass",
            "policy": "block",
            "blocked": "false",
            "summary": "Current output is present and non-empty.",
            "evidence": '["floorplan_ecc/output/gcd_Floorplan.def.gz"]',
        }

    def test_detail_checklist_falls_back_to_home(self, tmp_path, capsys, plain_records):
        ws = create_step_workspace(tmp_path, with_home_checklist=True)
        os.remove(os.path.join(ws, "floorplan_ecc", "checklist.json"))

        rc, records = run_step(
            step_args(tmp_path, "floorplan", "--section", "checklist", "--plain"),
            capsys,
            plain_records,
        )

        assert rc == 0
        head, summary, item = records
        assert summary["source"] == "home"
        assert summary["passed"] == "1"
        assert summary["blocked"] == "0"
        assert item["id"] == "artifact.floorplan.def"

    def test_detail_unavailable_sections(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path, with_drc=False)

        rc, records = run_step(
            step_args(tmp_path, "timing_optimization", "--plain"), capsys, plain_records
        )

        assert rc == 0
        statuses = {r["section"]: r["section_status"] for r in records if "section_status" in r}
        # The sizer step has run facts but no analysis or checklist outputs.
        assert statuses == {"analysis": "unavailable", "checklist": "unavailable"}
        feature_keys = [r["key"] for r in records if r.get("section") == "feature"]
        assert feature_keys == [
            "run.peak_memory_mb",
            "run.runtime_seconds",
            "run.state",
        ]

    def test_detail_text(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path)

        rc = cli_main.run(step_args(tmp_path, "drc"))
        out = capsys.readouterr().out

        assert rc == 0
        assert "[BLOCK] qor.drc.clean - drc_count=336 == 0" in out
        assert "[failed] Final DRC clean - drc_count=336 (required == 0)" in out

    def test_detail_text_on_ascii_stdout(self, tmp_path, monkeypatch):
        create_step_workspace(tmp_path)

        with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
            monkeypatch.setattr(sys, "stdout", output)
            rc = cli_main.run(step_args(tmp_path, "drc"))
            captured = output.buffer.getvalue()

        assert rc == 0
        assert b"[BLOCK] qor.drc.clean - drc_count=336 == 0" in captured
        assert b"[failed] Final DRC clean - drc_count=336 (required == 0)" in captured


class TestStepErrors:
    def test_unknown_step(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path, with_drc=False)

        rc, records = run_step(step_args(tmp_path, "nope", "--plain"), capsys, plain_records)

        assert rc == 1
        assert records == [
            {
                "kind": "error",
                "error": "unknown_step",
                "step": "nope",
                "available": '["floorplan", "timing_optimization"]',
                "inspect": f"ecc report step --project {tmp_path} --workspace ws",
            }
        ]

    def test_invalid_section(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path, with_drc=False)

        rc, records = run_step(
            step_args(tmp_path, "floorplan", "--section", "bogus", "--plain"), capsys, plain_records
        )

        assert rc == 1
        assert records[0]["error"] == "invalid_section"
        assert records[0]["sections"] == '["feature", "analysis", "checklist", "outputs"]'

    def test_section_requires_step(self, tmp_path, capsys, plain_records):
        create_step_workspace(tmp_path, with_drc=False)

        rc, records = run_step(
            step_args(tmp_path, "--section", "analysis", "--plain"), capsys, plain_records
        )

        assert rc == 1
        assert records[0]["error"] == "section_requires_step"

    def test_missing_workspace_directory(self, tmp_path, capsys, plain_records):
        rc, records = run_step(
            step_args(tmp_path, "--plain", workspace="absent"), capsys, plain_records
        )

        assert rc == 1
        assert records[0]["error"] == "missing_workspace"
        assert records[0]["workspace"] == str(tmp_path / "absent")


class TestStepReadOnly:
    def test_invocation_writes_nothing(self, tmp_path, capsys, plain_records):
        ws = create_step_workspace(tmp_path)

        def snapshot():
            return sorted(
                os.path.join(root, name) for root, _dirs, files in os.walk(ws) for name in files
            )

        before = snapshot()
        cli_main.run(step_args(tmp_path))
        cli_main.run(step_args(tmp_path, "floorplan", "--plain"))

        assert snapshot() == before
