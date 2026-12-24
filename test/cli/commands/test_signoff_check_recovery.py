"""Public `ecc signoff check` recovery, reconciliation, and schema-version tests."""

import json
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.results import SCHEMA_VERSION, STATE_FILE, results_digest
from chipcompiler.data.workspace import create_workspace
from test.cli.commands.test_signoff_check import _write_metric
from test.flow_fixture import step_fields


def _create_real_workspace(
    tmp_path: Path,
    create_cli_project,
    minimal_ics55_pdk_factory,
    name: str = "default",
) -> tuple[str, Path]:
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    project_dir = create_cli_project(pdk_root=pdk)
    ws = Path(project_dir) / name
    created = create_workspace(
        directory=str(ws),
        origin_def="",
        origin_verilog=str(Path(project_dir) / "rtl" / "gcd.v"),
        pdk="ics55",
        pdk_root=str(pdk),
        parameters={"design": "gcd", "top_module": "gcd", "clock": "clk", "frequency_max": 100.0},
    )
    assert created is not None
    return project_dir, ws


@pytest.mark.parametrize(
    "steps",
    [
        [
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Failed",
                "category": "SYN",
                "directory": "synthesis_yosys",
            },
            None,
        ],
        [
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Failed",
                "category": "SYN",
                "directory": "synthesis_yosys",
            },
            {"name": "routing", "state": "Success"},
        ],
        [
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Failed",
                "category": "SYN",
                "directory": "synthesis_yosys",
            },
            {"name": "drc"},
        ],
        [
            {"name": [], "state": "Incomplete"},
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Failed",
                "category": "SYN",
                "directory": "synthesis_yosys",
            },
        ],
        [
            {
                "name": "synthesis",
                "tool": "yosys",
                "state": "Failed",
                "category": "SYN",
                "directory": "synthesis_yosys",
            },
            {"name": [], "state": "Incomplete"},
        ],
    ],
    ids=[
        "null_step",
        "missing_directory",
        "missing_state",
        "unhashable_name_first",
        "unhashable_name_second",
    ],
)
def test_public_signoff_check_preserves_failed_flow_gate_with_malformed_step_entry(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records, steps
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory
    )
    (ws / "home" / "flow.json").write_text(
        json.dumps({"schema_version": 3, "steps": steps}),
        encoding="utf-8",
    )
    (ws / "home" / "checklist.json").write_text('{"status": "ready"}', encoding="utf-8")

    rc = cli_main.run(["signoff", "check", "--project", project_dir, "--plain"])

    assert rc == 6
    records = plain_records(capsys.readouterr().out)
    assert records[0]["status"] == "fail"
    gates = {r["gate"]: r["status"] for r in records[1:] if "gate" in r}
    assert gates["flow_complete"] == "fail"
    assert gates["checklist_ready"] == "fail"
    assert gates["drc_clean"] == "unknown"


def test_public_signoff_check_rejects_bad_selector_even_when_default_has_failed_flow(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory
    )
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Failed",
                        "category": "SYN",
                        "directory": "synthesis_yosys",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(
        ["signoff", "check", "--project", project_dir, "--workspace", "bad/name", "--plain"]
    )

    assert rc == 1
    records = plain_records(capsys.readouterr().out)
    assert len(records) == 1
    assert records[0]["error"] == "invalid_workspace"


def test_public_signoff_check_recovers_reconciled_emir_failure_and_uses_canonical_assessment(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory
    )
    emir_steps = [
        {
            "name": "emir",
            "tool": "ecc",
            "state": "Incomplete",
            **step_fields("emir", "ecc"),
        }
    ]
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": emir_steps,
                STEP_RESULTS_DIGEST_FIELD: results_digest(emir_steps),
            }
        ),
        encoding="utf-8",
    )
    (ws / "home" / "checklist.json").write_text('{"status": "ready"}', encoding="utf-8")
    (ws / "emir_ecc").mkdir(exist_ok=True)
    (ws / "emir_ecc" / STATE_FILE).write_text(
        json.dumps(
            {"schema_version": SCHEMA_VERSION, "step": "emir", "tool": "ecc", "state": "Failed"}
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(["signoff", "check", "--project", project_dir, "--plain"])

    assert rc == 6
    records = plain_records(capsys.readouterr().out)
    gates = {r["gate"]: r["status"] for r in records[1:] if "gate" in r}
    reasons = {r["gate"]: r["reason"] for r in records[1:] if "gate" in r}
    assert gates["flow_complete"] == "fail"
    assert gates["checklist_ready"] == "fail"
    assert reasons["checklist_ready"] == "checklist_blocked"


def test_public_signoff_check_ignores_stale_metrics_and_lec_when_reconciled_skipped(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory, name="reconciled"
    )
    drc_steps = [
        {
            "name": "drc",
            "tool": "ecc",
            "state": "Success",
            **step_fields("drc", "ecc"),
        },
        {
            "name": "post_route_lec",
            "tool": "kepler_formal",
            "state": "Success",
            **step_fields("post_route_lec", "kepler_formal"),
        },
    ]
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": drc_steps,
                STEP_RESULTS_DIGEST_FIELD: results_digest(drc_steps),
            }
        ),
        encoding="utf-8",
    )
    _write_metric(ws, "drc", {"drc_count": 0}, write_flow=False)
    (ws / "drc_ecc" / STATE_FILE).write_text(
        json.dumps(
            {"schema_version": SCHEMA_VERSION, "step": "drc", "tool": "ecc", "state": "Skipped"}
        ),
        encoding="utf-8",
    )
    lec_dir = ws / "post_route_lec_kepler_formal"
    (lec_dir / "output").mkdir(parents=True, exist_ok=True)
    (lec_dir / "output" / "run_result.json").write_text('{"status": "proven"}', encoding="utf-8")
    (lec_dir / STATE_FILE).write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "step": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Skipped",
            }
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(
        [
            "signoff",
            "check",
            "--profile",
            "physical_signoff",
            "--project",
            project_dir,
            "--workspace",
            "reconciled",
            "--plain",
        ]
    )

    records = plain_records(capsys.readouterr().out)
    gates = {r["gate"]: r["status"] for r in records[1:] if "gate" in r}
    assert rc in (6, 7)
    assert gates["flow_complete"] == "pass"
    assert gates["drc_clean"] == "unknown"
    assert gates["lec_proven"] == "unknown"


def test_signoff_check_leaves_pending_import_for_recovery(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory
):
    from chipcompiler.project.import_journal import IMPORT_JOURNAL_FILENAME

    project_dir, _ = _create_real_workspace(tmp_path, create_cli_project, minimal_ics55_pdk_factory)
    journal = Path(project_dir) / IMPORT_JOURNAL_FILENAME
    pending = json.dumps({"version": 1, "entries": [], "created_dirs": []})
    journal.write_text(pending)
    cli_main.run(["signoff", "check", "--project", project_dir, "--json"])
    assert journal.read_text() == pending


def test_public_signoff_check_rejects_unsupported_flow_schema_version(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory, name="future_flow"
    )
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 999,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Failed",
                        "category": "SYN",
                        "directory": "synthesis_yosys",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(
        ["signoff", "check", "--project", project_dir, "--workspace", "future_flow", "--plain"]
    )

    records = plain_records(capsys.readouterr().out)
    assert rc == 1
    assert len(records) == 1
    assert records[0]["error"] == "invalid_workspace"


def test_public_signoff_check_rejects_unsupported_params_schema_version_with_unstart_flow(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory, name="future_params"
    )
    params_path = ws / "home" / "params.toml"
    params_path.write_text(
        params_path.read_text(encoding="utf-8").replace(
            "schema_version = 4", "schema_version = 999", 1
        ),
        encoding="utf-8",
    )
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Unstart",
                        "category": "PNR",
                        "directory": "synthesis_yosys",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(
        ["signoff", "check", "--project", project_dir, "--workspace", "future_params", "--plain"]
    )

    records = plain_records(capsys.readouterr().out)
    assert rc == 1
    assert len(records) == 1
    assert records[0]["error"] == "invalid_workspace"


def test_public_signoff_check_recovers_unhashable_reconciled_state_beside_failed_step(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, plain_records
):
    project_dir, ws = _create_real_workspace(
        tmp_path, create_cli_project, minimal_ics55_pdk_factory, name="bad_reconciled_state"
    )
    steps = [
        {
            "name": "emir",
            "tool": "ecc",
            "state": "Success",
            **step_fields("emir", "ecc"),
        },
        {
            "name": "synthesis",
            "tool": "yosys",
            "state": "Failed",
            "category": "PNR",
            "directory": "synthesis_yosys",
        },
    ]
    (ws / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": steps,
                STEP_RESULTS_DIGEST_FIELD: results_digest(steps),
            }
        ),
        encoding="utf-8",
    )
    (ws / "emir_ecc").mkdir(exist_ok=True)
    (ws / "emir_ecc" / STATE_FILE).write_text(
        json.dumps(
            {"schema_version": SCHEMA_VERSION, "step": "emir", "tool": "ecc", "state": ["bad"]}
        ),
        encoding="utf-8",
    )

    rc = cli_main.run(
        [
            "signoff",
            "check",
            "--project",
            project_dir,
            "--workspace",
            "bad_reconciled_state",
            "--plain",
        ]
    )

    assert rc == 6
    records = plain_records(capsys.readouterr().out)
    gates = {r["gate"]: r["status"] for r in records[1:] if "gate" in r}
    assert gates["flow_complete"] == "fail"
    assert gates["checklist_ready"] == "fail"
