import json

import pytest

from chipcompiler.cli.command_handlers.signoff_check import (
    _artifact_gate,
    _checker_gate,
    _flow_gate,
    _lec_gate,
    _metric_checker_gate,
    _netlist_artifact_gate,
    _overall,
    _qor_gate,
    _sta_gate,
)
from chipcompiler.engine.signoff.lec_evidence import evaluate_post_route_lec


def _write_step_flow(root, *steps):
    home = root / "home"
    home.mkdir(exist_ok=True)
    flow_path = home / "flow.json"
    existing = json.loads(flow_path.read_text(encoding="utf-8")) if flow_path.is_file() else {}
    entries = list(existing.get("steps", []))
    by_name = {entry["name"]: idx for idx, entry in enumerate(entries) if isinstance(entry, dict)}
    for entry in steps:
        if entry["name"] in by_name:
            entries[by_name[entry["name"]]] = entry
        else:
            entries.append(entry)
    flow_path.write_text(
        json.dumps({"schema_version": 3, "steps": entries}),
        encoding="utf-8",
    )


def _write_metric(root, step, metrics, *, write_flow=True):
    path = root / f"{step}_ecc" / "analysis" / "qor_metrics.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "step": step,
                "tool": "ecc",
                "status": "success",
                "metrics": [
                    {"id": metric, "value": value, "unit": "count"}
                    for metric, value in metrics.items()
                ],
            }
        ),
        encoding="utf-8",
    )
    if write_flow:
        _write_step_flow(
            root,
            {
                "name": step,
                "tool": "ecc",
                "state": "Success",
                "category": "SIGNOFF",
                "directory": f"{step}_ecc",
            },
        )
    return path


def test_flow_gate_requires_all_steps_success(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "flow.json").write_text(
        json.dumps({"schema_version": 3, "steps": [{"state": "Success"}, {"state": "Ongoing"}]}),
        encoding="utf-8",
    )

    assert _flow_gate(tmp_path)["status"] == "fail"


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "routing", "state": "Incomplete"}],
            "fail",
        ),
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "routing", "state": "Invalid"}],
            "fail",
        ),
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "cts", "state": "Skipped"}],
            "pass",
        ),
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "emir", "state": "Incomplete"}],
            "pass",
        ),
        (
            [
                {"name": "synthesis", "state": "Success"},
                {"name": "antenna_check", "state": "Incomplete"},
            ],
            "pass",
        ),
        (
            [{"name": "synthesis", "state": "Failed"}, {"name": "harden", "state": "BogusState"}],
            "fail",
        ),
        ([{"name": "synthesis", "state": "Blocked"}], "fail"),
        (
            [{"name": "synthesis", "state": "Unstart"}, {"name": "harden", "state": "BogusState"}],
            "fail",
        ),
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "harden", "state": "BogusState"}],
            "unknown",
        ),
        ([{"name": "synthesis", "state": "Failed"}, None], "fail"),
        ([{"name": "synthesis", "state": "Success"}, None], "unknown"),
        ([{"name": "synthesis", "state": "BogusState"}], "unknown"),
    ],
)
def test_flow_gate_handles_real_step_states_skipped_and_advisory_steps(tmp_path, steps, expected):
    home = tmp_path / "home"
    home.mkdir()
    (home / "flow.json").write_text(
        json.dumps({"schema_version": 3, "steps": steps}),
        encoding="utf-8",
    )

    assert _flow_gate(tmp_path)["status"] == expected


def test_flow_gate_checks_only_successful_harden_using_ledger_design(tmp_path):
    harden = {"name": "harden", "state": "Skipped", "directory": "harden_ecc"}
    flow = {"design": "chip", "steps": [{"name": "sta", "state": "Success"}, harden]}
    assert _flow_gate(tmp_path, flow_data=flow)["status"] == "pass"
    harden["state"] = "Success"
    assert _flow_gate(tmp_path, flow_data=flow)["reason"] == "timing_models_incomplete"
    output = tmp_path / "harden_ecc/output"
    output.mkdir(parents=True)
    (output / "chip_harden.lib").write_text("library(chip) {}")
    assert _flow_gate(tmp_path, flow_data=flow)["status"] == "pass"


def test_qor_gate_does_not_treat_missing_score_as_pass(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "qor_report.json").write_text("{}", encoding="utf-8")

    assert _qor_gate(tmp_path)["status"] == "unknown"


def test_metric_checker_gate_uses_zero_as_clean(tmp_path):
    path = _write_metric(tmp_path, "drc", {"drc_count": 0})

    result = _metric_checker_gate(tmp_path, "drc")

    assert result["status"] == "pass"
    assert result["violation_count"] == 0
    assert result["source"] == str(path)
    assert result["stale"] is False
    assert result["provisional"] is False


def test_metric_checker_gate_reports_real_count_not_checklist_count(tmp_path):
    path = _write_metric(tmp_path, "drc", {"drc_count": 7})

    result = _metric_checker_gate(tmp_path, "drc")

    assert result["status"] == "fail"
    assert result["reason"] == "drc_violations"
    assert result["violation_count"] == 7
    assert result["failed_items"] == ["drc=7"]
    assert result["source"] == str(path)


def test_metric_checker_gate_separates_sta_setup_and_hold(tmp_path):
    _write_metric(
        tmp_path,
        "sta",
        {"sta_setup_violation_count": 0, "sta_hold_violation_count": 3},
    )

    setup = _metric_checker_gate(tmp_path, "sta", "sta_setup_violation_count")
    hold = _metric_checker_gate(tmp_path, "sta", "sta_hold_violation_count")

    assert setup["status"] == "pass"
    assert setup["violation_count"] == 0
    assert hold["status"] == "fail"
    assert hold["violation_count"] == 3


def test_metric_checker_gate_does_not_treat_missing_count_as_clean(tmp_path):
    _write_metric(tmp_path, "drc", {"route_dr_total_violation_count": 0})

    result = _metric_checker_gate(tmp_path, "drc")

    assert result["status"] == "unknown"
    assert result["violation_count"] is None
    assert result["provisional"] is True


def test_checker_gate_reports_failed_checklist_evidence(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "checklist.json").write_text(
        json.dumps({"checklist": [{"category": "drc", "state": "failed"}]}),
        encoding="utf-8",
    )

    result = _checker_gate(tmp_path, "drc")
    assert result["status"] == "fail"
    assert result["failed_items"] == [""]


def test_checker_gate_reads_step_checklist_and_quality_gate(tmp_path):
    checklist = tmp_path / "drc_ecc" / "checklist.json"
    checklist.parent.mkdir()
    checklist.write_text(
        json.dumps(
            {
                "checklist": [
                    {"category": "quality_gate", "state": "pass"},
                    {"category": "artifact", "state": "pass"},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = _checker_gate(tmp_path, "drc")
    assert result["status"] == "pass"
    assert result["source"] == "drc_ecc/checklist.json"


def test_overall_preserves_unknown_when_no_gate_fails():
    assert _overall({"a": {"status": "pass"}, "b": {"status": "unknown"}}) == "unknown"
    assert _overall({"a": {"status": "fail"}, "b": {"status": "unknown"}}) == "fail"
    assert (
        _overall(
            {"required": {"status": "pass"}, "informational": {"status": "unknown"}},
            ("required",),
        )
        == "pass"
    )


def test_lec_gate_rejects_proven_result_without_identities(tmp_path):
    _write_step_flow(
        tmp_path,
        {
            "name": "post_route_lec",
            "tool": "kepler_formal",
            "state": "Success",
            "category": "SIGNOFF",
            "directory": "post_route_lec_kepler_formal",
        },
    )
    output = tmp_path / "post_route_lec_kepler_formal" / "output"
    output.mkdir(parents=True)
    (output / "run_result.json").write_text('{"status": "proven"}', encoding="utf-8")

    assert _lec_gate(evaluate_post_route_lec(tmp_path)) == {
        "status": "fail",
        "reason": "lec_stale",
        "source": str((output / "run_result.json").relative_to(tmp_path)),
        "stale": True,
    }


def test_artifact_gate_requires_one_nonempty_file(tmp_path):
    output = tmp_path / "harden_ecc" / "output"
    output.mkdir(parents=True)
    artifact = output / "design.gds"
    artifact.write_bytes(b"gds")

    checklist = output.parent / "checklist.json"
    checklist.write_text(
        json.dumps(
            {
                "checklist": [
                    {
                        "title": "Harden GDS",
                        "state": "pass",
                        "source": {"path": "harden_ecc/output/design.gds"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    result = _artifact_gate(tmp_path, "Harden GDS", "harden_ecc/checklist.json")
    assert result["status"] == "pass"


@pytest.mark.parametrize("checklist", [[None, "malformed"], "malformed"])
def test_artifact_gate_ignores_malformed_checklist_entries(tmp_path, checklist):
    checklist_path = tmp_path / "harden_ecc" / "checklist.json"
    checklist_path.parent.mkdir()
    checklist_path.write_text(json.dumps({"checklist": checklist}), encoding="utf-8")

    result = _artifact_gate(tmp_path, "Harden GDS", "harden_ecc/checklist.json")

    assert result == {
        "status": "unknown",
        "reason": "artifact_evidence_unavailable",
        "source": "harden_ecc/checklist.json",
    }


def test_sta_gate_separates_setup_and_hold(tmp_path):
    checklist = tmp_path / "sta_ecc" / "checklist.json"
    checklist.parent.mkdir()
    checklist.write_text(
        json.dumps(
            {
                "checklist": [
                    {
                        "id": "sta.setup",
                        "title": "STA setup closure",
                        "category": "quality_gate",
                        "state": "pass",
                    },
                    {
                        "id": "sta.hold",
                        "title": "STA hold closure",
                        "category": "quality_gate",
                        "state": "failed",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    assert _sta_gate(tmp_path, "setup")["status"] == "pass"
    assert _sta_gate(tmp_path, "hold")["status"] == "fail"


def test_flow_gate_reports_ongoing_as_fail(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "flow.json").write_text(
        json.dumps({"schema_version": 3, "steps": [{"state": "Ongoing"}]}), encoding="utf-8"
    )

    assert _flow_gate(tmp_path)["status"] == "fail"


def test_checker_gate_reports_drc_failure(tmp_path):
    checklist = tmp_path / "drc_ecc" / "checklist.json"
    checklist.parent.mkdir()
    checklist.write_text(
        json.dumps(
            {
                "checklist": [
                    {"category": "quality_gate", "state": "failed", "title": "DRC violations"}
                ]
            }
        ),
        encoding="utf-8",
    )

    assert _checker_gate(tmp_path, "drc")["status"] == "fail"


def test_lec_gate_reports_non_proven(tmp_path):
    _write_step_flow(
        tmp_path,
        {
            "name": "post_route_lec",
            "tool": "kepler_formal",
            "state": "Success",
            "category": "SIGNOFF",
            "directory": "post_route_lec_kepler_formal",
        },
    )
    output = tmp_path / "post_route_lec_kepler_formal" / "output"
    output.mkdir(parents=True)
    (output / "run_result.json").write_text('{"status": "failed"}', encoding="utf-8")

    gate = _lec_gate(evaluate_post_route_lec(tmp_path))
    assert (gate["status"], gate["reason"]) == ("fail", "lec_not_proven")


@pytest.mark.parametrize("flow_data", [{}, {"steps": []}])
def test_empty_flow_snapshot_never_certifies_stale_checker_or_lec_evidence(tmp_path, flow_data):
    _write_metric(tmp_path, "drc", {"drc_count": 0}, write_flow=False)
    output = tmp_path / "post_route_lec_kepler_formal" / "output"
    output.mkdir(parents=True)
    (output / "run_result.json").write_text('{"status": "proven"}', encoding="utf-8")

    drc = _metric_checker_gate(tmp_path, "drc", flow_data=flow_data)
    lec = _lec_gate(evaluate_post_route_lec(tmp_path, flow_data=flow_data))

    assert drc["status"] == "unknown"
    assert drc["provisional"] is True
    assert drc["reason"] == "drc_evidence_unavailable"
    assert lec["status"] == "unknown"
    assert lec["reason"] == "lec_evidence_unavailable"


def test_lec_gate_uses_recorded_step_directory_not_fallback(tmp_path):
    stale = tmp_path / "post_route_lec_kepler_formal" / "output"
    stale.mkdir(parents=True)
    (stale / "old_result.json").write_text('{"status": "proven"}', encoding="utf-8")
    (tmp_path / "current_lec" / "output").mkdir(parents=True)

    sibling_bad = {
        "schema_version": 3,
        "steps": [
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Success",
                "category": "PNR",
                "directory": "bad/dir",
            },
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Success",
                "category": "SIGNOFF",
                "directory": "current_lec",
            },
        ],
    }
    missing = evaluate_post_route_lec(tmp_path, flow_data=sibling_bad)
    assert missing.stale and _lec_gate(missing)["status"] == "unknown"

    lec_bad = {
        "schema_version": 3,
        "steps": [
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Success",
                "category": "SIGNOFF",
                "directory": "bad/dir",
            }
        ],
    }
    assert _lec_gate(evaluate_post_route_lec(tmp_path, flow_data=lec_bad))["status"] == "unknown"


def test_duplicate_lec_and_checker_rows_never_certify_stale_pass(tmp_path):
    older_lec = tmp_path / "older_lec" / "output"
    older_lec.mkdir(parents=True)
    (older_lec / "run_result.json").write_text('{"status": "proven"}', encoding="utf-8")
    _write_metric(tmp_path, "drc", {"drc_count": 0}, write_flow=False)

    duplicate_flow = {
        "schema_version": 3,
        "steps": [
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Success",
                "category": "SIGNOFF",
                "directory": "older_lec",
            },
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Skipped",
                "category": "SIGNOFF",
                "directory": "newer_lec",
            },
            {
                "name": "drc",
                "tool": "ecc",
                "state": "Success",
                "category": "SIGNOFF",
                "directory": "drc_ecc",
            },
            {
                "name": "drc",
                "tool": "ecc",
                "state": "Skipped",
                "category": "SIGNOFF",
                "directory": "drc_ecc_new",
            },
        ],
    }

    duplicate = evaluate_post_route_lec(tmp_path, flow_data=duplicate_flow)
    assert _lec_gate(duplicate)["status"] == "unknown"
    assert _metric_checker_gate(tmp_path, "drc", flow_data=duplicate_flow)["status"] == "unknown"


def test_netlist_gate_rejects_external_path(tmp_path):
    output = tmp_path / "post_route_lec_kepler_formal" / "output"
    output.mkdir(parents=True)
    (output / "run_result.json").write_text(
        json.dumps({"gate_verilog": "/tmp/external.v.gz"}), encoding="utf-8"
    )

    result = _netlist_artifact_gate(evaluate_post_route_lec(tmp_path))
    assert result["status"] == "unknown"
    assert result["reason"] == "artifact_outside_workspace"


def test_contract_gate_normalizes_optional_evidence_fields():
    from chipcompiler.cli.command_handlers.signoff_check import _contract_gate

    result = _contract_gate({"status": "fail", "reason": "drc_violations", "violation_count": 4})

    assert result == {
        "status": "fail",
        "reason": "drc_violations",
        "source": None,
        "failed_items": [],
        "violation_count": 4,
        "stale": False,
        "provisional": False,
    }


def test_contract_gate_preserves_artifact_identity_fields():
    from chipcompiler.cli.command_handlers.signoff_check import _contract_gate

    result = _contract_gate(
        {
            "status": "pass",
            "source": "harden_ecc/output/design.gds",
            "bytes": 12,
            "sha256": "abc",
        }
    )

    assert result["bytes"] == 12
    assert result["sha256"] == "abc"
    assert result["stale"] is False
    assert result["provisional"] is False


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [("pass", 0), ("fail", 6), ("unknown", 7)],
)
def test_signoff_contract_exit_code_matrix(monkeypatch, tmp_path, status, expected_code):
    from types import SimpleNamespace

    import chipcompiler.cli.command_handlers.signoff_check as module
    from chipcompiler.cli.core.types import CommandContext, OutputMode

    home = tmp_path / "home"
    home.mkdir()
    (home / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "harden",
                        "tool": "ecc",
                        "state": "Success",
                        "category": "PNR",
                        "directory": "harden_ecc",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (home / "qor_report.json").write_text(json.dumps({"score": 90}), encoding="utf-8")
    monkeypatch.setattr(
        module,
        "resolve_loaded_workspace",
        lambda command_input, ctx: (SimpleNamespace(directory=str(tmp_path)), None),
    )
    monkeypatch.setattr(module, "workspace_display", lambda command_input, ctx: "default")
    monkeypatch.setattr(
        "chipcompiler.engine.signoff.export.inspect_signoff_package",
        lambda workspace: {"status": "ready"},
    )
    gates = {name: {"status": status} for name in module._PROFILES["rtl2gds"]}
    monkeypatch.setattr(module, "_flow_gate", lambda root, **_kwargs: gates["flow_complete"])
    monkeypatch.setattr(module, "_qor_gate", lambda root: gates["qor_available"])
    monkeypatch.setattr(module, "_checklist_gate", lambda review: gates["checklist_ready"])
    monkeypatch.setattr(
        module, "_metric_checker_gate", lambda root, *args, **_kwargs: {"status": status}
    )
    result = module.check(
        SimpleNamespace(profile="rtl2gds"),
        CommandContext("", None, "", None, OutputMode.JSON),
    )
    assert result.exit_code == expected_code
    assert result.records[0]["status"] == status
    assert all("status" in record for record in result.records[1:])


@pytest.mark.parametrize(
    ("checker", "metric_id"),
    [
        ("drc", "drc_count"),
        ("lvs", "lvs_count"),
        ("sta", "sta_setup_violation_count"),
    ],
)
def test_skipped_checker_never_passes_signoff(tmp_path, checker, metric_id):
    from chipcompiler.data.workspace import build_dynamic_flow_data

    ledger = build_dynamic_flow_data({"preset": "rtl2gds", "skip_steps": [checker]})
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "flow.json").write_text(json.dumps(ledger))
    # Clean evidence left in the tree (a copied or reused directory) is not
    # evidence of a checker this ledger does not run.
    _write_metric(tmp_path, checker, {metric_id: 0}, write_flow=False)

    result = _metric_checker_gate(tmp_path, checker, metric_id)

    assert result == {
        "source": None,
        "violation_count": None,
        "failed_items": [],
        "stale": False,
        "provisional": True,
        "status": "unknown",
        "reason": f"{checker}_evidence_unavailable",
    }


def test_malformed_complete_ledger_without_harden_directory_returns_invalid_workspace(
    tmp_path, capsys
):
    from chipcompiler.cli import main as cli_main

    ws = tmp_path / "ws"
    (ws / "home").mkdir(parents=True)
    (ws / "home/flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {"name": "harden", "tool": "ecc", "category": "BACKEND", "state": "Success"}
                ],
            }
        )
    )
    (ws / "harden_ecc/output").mkdir(parents=True)
    (ws / "harden_ecc/output/gcd_harden.lib").write_text("library(gcd){}\n")

    rc = cli_main.run(
        ["signoff", "check", "--workspace", str(ws), "--profile", "physical_signoff", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload[0]["error"] == "invalid_workspace"


def test_clean_rtl2gds_with_successful_advisories_passes(tmp_path, capsys):
    from chipcompiler.cli import main as cli_main
    from chipcompiler.data import load_workspace
    from chipcompiler.data.artifacts.gds import gds_merge_metadata_path
    from chipcompiler.data.artifacts.identity import file_fingerprint
    from chipcompiler.tools.ecc.gds_merge import GdsMergeOutcome
    from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
    from test.engine.test_signoff_lineage import _init_project_with_parent, _rate_physical_gates
    from test.flow_fixture import step_fields
    from test.test_signoff_package import _qor_gate, _qor_summary, _write, _write_json

    project, root = _init_project_with_parent(tmp_path)
    flow_path = root / "home/flow.json"
    flow = json.loads(flow_path.read_text())
    for name, before in (("antenna_check", "post_route_lec"), ("emir", "harden")):
        index = next(i for i, step in enumerate(flow["steps"]) if step["name"] == before)
        flow["steps"].insert(
            index, {"name": name, "tool": "ecc", "state": "Success", **step_fields(name, "ecc")}
        )
    _write_json(flow_path, flow)
    _write_json(
        root / "antenna_check_ecc/analysis/qor_summary.json",
        _qor_summary(_qor_gate("qor.antenna.clean", "Antenna clean")),
    )
    _write(root / "emir_ecc/report/ir.rpt", "1.0 1 VDD (0,0) M1\n")
    _write(
        root / "emir_ecc/report/em_summary.csv",
        "violations,evaluated,applicable,coverage_percent\n0,1,1,100\n",
    )
    gds = root / "harden_ecc/output/gcd_harden.gds"
    merge = GdsMergeOutcome("complete", 1, 0, file_fingerprint(gds))
    _write_json(gds_merge_metadata_path(gds), merge.to_dict())
    _write(gds.with_suffix(".png"))
    _rate_physical_gates(root)
    workspace = load_workspace(root, read_only=True)
    checklist = rebuild_home_checklist(workspace)
    assert checklist["status"] == "ready"

    capsys.readouterr()
    rc = cli_main.run(
        ["signoff", "check", "--project", str(project), "--workspace", root.name, "--json"]
    )
    result = json.loads(capsys.readouterr().out)
    assert (rc, result[0]["profile"], result[0]["status"]) == (0, "rtl2gds", "pass")
