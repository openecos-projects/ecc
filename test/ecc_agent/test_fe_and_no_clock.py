import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from ecc_agent.main import _discover, _parser
from ecc_agent.tools.local_read import LocalRead
from ecc_agent.tools.runner import EccSubprocessRunner


def _call(registry, name, arguments):
    response = registry.call(name, arguments)
    return response["isError"], json.loads(response["content"][0]["text"])


@pytest.fixture
def frontend(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ecc_agent.main.discover_optional_tools",
        lambda: {"ecc_fe": "/bin/ecc-fe", "chipgeom_probe_cli": None},
    )
    run = Mock()
    monkeypatch.setattr("ecc_agent.tools.runner.subprocess.run", run)

    def registry(policy="read-only", *options):
        args = _parser().parse_args(["--project", str(tmp_path), "--policy", policy, *options])
        return _discover(args)[1]

    return registry, run


@pytest.mark.parametrize("args", [{}, {"projectId": "chip"}])
def test_fe_check_legacy_calls(frontend, tmp_path, args):
    registry, run = frontend
    project = tmp_path / args.get("projectId", ".")
    project.mkdir(exist_ok=True)
    result = {"records": [{"kind": "check", "status": "passed"}]}
    run.return_value = CompletedProcess([], 0, json.dumps(result), "")

    assert _call(registry(), "ecc_fe_check", args) == (False, result)
    assert run.call_args.args[0] == ["/bin/ecc-fe", "check", "--project", str(project), "--json"]
    assert run.call_args.kwargs["shell"] is False


def test_fe_status_filters_step_and_passes_direct_workspace(frontend, tmp_path):
    registry, run = frontend
    workspace = tmp_path / "frontend output"
    workspace.mkdir()
    selected = {"kind": "step", "step": "review", "state": "success"}
    value = {"records": [{"kind": "workspace"}, selected, {"kind": "step", "step": "sim"}]}
    run.return_value = CompletedProcess([], 0, json.dumps(value), "")
    args = {"action": "status", "workspaceDir": workspace.name, "step": "review"}

    assert _call(registry(), "ecc_fe_check", args) == (False, {"records": [selected]})
    assert run.call_args.args[0] == [
        "/bin/ecc-fe",
        "status",
        "--workspace",
        str(workspace),
        "--json",
    ]


@pytest.mark.parametrize("workspace", ["../outside", "escape", "/absolute"])
def test_fe_workspace_is_guarded(frontend, tmp_path, workspace):
    registry, run = frontend
    (tmp_path / "escape").symlink_to(tmp_path.parent)

    assert _call(registry(), "ecc_fe_check", {"workspaceDir": workspace})[0]
    run.assert_not_called()


@pytest.mark.parametrize("action", ["qor", "coverage"])
def test_fe_qor_and_coverage_from_failed_simulation(frontend, tmp_path, action):
    registry, run = frontend
    detail = tmp_path / "run/review/report/frontend_detail.json"
    detail.parent.mkdir(parents=True)
    issue = {"source": "rtl/top.sv", "line": 17, "severity": "warning", "detail": "Check fanout"}
    detail.with_name("rtl_review.json").write_text(json.dumps({"issues": [issue] * 25}))
    metrics = {
        "passed_case_count": 4,
        "failed_case_count": 1,
        "line_coverage": 0.83,
        "branch_coverage": 0.66,
        "toggle_coverage": 0.51,
    }
    report = {
        "kind": "frontend_qor",
        "status": "failed",
        "detail_paths": {"review": str(detail)},
        "steps": {"review": "success", "sim": "failed"},
        "qor": {
            "sim": {
                "metrics": {"metrics": [{"id": key, "value": val} for key, val in metrics.items()]},
                "summary": {
                    "score": {
                        "components": [
                            {"id": "code_coverage", "evaluated": True, "earned": 3, "possible": 4}
                        ]
                    }
                },
            }
        },
    }
    run.return_value = CompletedProcess([], 1, json.dumps({"records": [report]}), "")

    expected = {
        "coverageScore": 75.0,
        "lineCoverage": 0.83,
        "branchCoverage": 0.66,
        "simCases": {"passed": 4, "failed": 1, "total": 5},
        "reviewFindings": [
            {"file": "rtl/top.sv", "line": 17, "severity": "warning", "message": "Check fanout"}
        ]
        * 20,
    }
    if action == "qor":
        expected.update(status="failed", steps=report["steps"], summaries={}, toggleCoverage=0.51)
    assert _call(registry(), "ecc_fe_check", {"action": action}) == (False, expected)
    assert run.call_args.args[0] == [
        "/bin/ecc-fe",
        "report",
        "qor",
        "--project",
        str(tmp_path),
        "--json",
    ]


@pytest.mark.parametrize(
    ("source", "normalized"),
    [("none", "none"), ("parameter", "declared"), ("detected", "inferred")],
)
def test_fe_handoff_reads_filelist_before_cleaning_up(frontend, tmp_path, source, normalized):
    registry, run = frontend
    port = None if source == "none" else "clk"

    def output(argv, **_kwargs):
        directory = Path(argv[argv.index("--output") + 1])
        assert not directory.is_relative_to(tmp_path)
        filelist = directory / "design.f"
        filelist.write_text("rtl/top.sv\n")
        record = {
            "kind": "handoff",
            "top": "top",
            "clock_port": port,
            "clock_port_source": source,
            "filelist": str(filelist),
            "sdc": None,
        }
        return CompletedProcess(argv, 0, json.dumps({"records": [record]}), "")

    run.side_effect = output

    assert _call(registry(), "ecc_fe_check", {"action": "handoff"}) == (
        False,
        {
            "top": "top",
            "clock_port": port,
            "clock_port_source": normalized,
            "filelist": "rtl/top.sv\n",
            "constraints": {"sdc": None},
        },
    )
    assert not Path(run.call_args.args[0][-2]).exists()


@pytest.mark.parametrize(
    "selection",
    [{"step": "sim"}, {"from": "review", "to": "sim"}, {"only": "sim"}],
)
def test_fe_run_requires_candidate_policy(frontend, tmp_path, selection):
    registry, run = frontend
    args = {"action": "run", **selection}
    assert _call(registry(), "ecc_fe_check", args) == (
        True,
        {"error": "ecc_fe_check requires the candidate policy"},
    )
    run.assert_not_called()

    result = {"records": [{"kind": "run", "status": "success"}]}
    run.return_value = CompletedProcess([], 0, json.dumps(result), "")
    assert _call(registry("candidate"), "ecc_fe_check", args) == (False, result)
    options = [token for key, value in selection.items() for token in (f"--{key}", value)]
    assert run.call_args.args[0] == [
        "/bin/ecc-fe",
        "run",
        "--project",
        str(tmp_path),
        *options,
        "--json",
    ]


def test_fe_unsupported_subcommand(frontend):
    registry, run = frontend
    run.return_value = CompletedProcess([], 2, "", "No such command 'qor'.")

    assert _call(registry(), "ecc_fe_check", {"action": "coverage"}) == (
        True,
        {"error": "Installed ecc-fe does not support report qor"},
    )


def test_fe_run_rejects_option_as_step(frontend):
    registry, run = frontend
    assert _call(registry("candidate"), "ecc_fe_check", {"action": "run", "only": "--force"}) == (
        True,
        {"error": "Invalid ECC-FE only step name"},
    )
    run.assert_not_called()


def test_clockless_project_info_preserves_config_without_manifest(tmp_path):
    config = "[flow]\nno_clock = true\n"
    (tmp_path / "ecc.toml").write_text(config)
    runner = Mock(spec=EccSubprocessRunner)
    runner.run.return_value = config

    assert LocalRead(tmp_path, runner, {}).project_info({}) == {"config": config, "noClock": True}


@pytest.mark.parametrize(
    ("frequency", "budget", "source"),
    [(70, 14.286, "design.frequency_mhz"), (None, 10.0, "default_100mhz")],
)
def test_clockless_project_diagnostics(tmp_path, frequency, budget, source):
    manifest = {
        "name": "combinational",
        "workspaces": [{"workspace_id": "w", "workspace_path": "w"}],
    }
    (tmp_path / "project.json").write_text(json.dumps(manifest))
    config = "[flow]\nno_clock = true\n"
    if frequency is not None:
        config += f"[design]\nfrequency_mhz = {frequency}\n"
    (tmp_path / "ecc.toml").write_text(config)
    runner = Mock(spec=EccSubprocessRunner)
    runner.run.side_effect = [
        {
            "next_actions": [
                "Fix the missing clock tree",
                "ecc run --only cts",
                "Read timing report",
            ]
        },
        [{"step": "cts", "status": "skipped"}],
        [],
    ]
    reader = LocalRead(tmp_path, runner, {})

    assert reader.project_info({}) == {**manifest, "noClock": True}
    assert reader.diagnose({"workspaceId": "w"}) == {
        "next_actions": ["Read timing report"],
        "stepFailures": [],
        "notices": [],
        "no_clock": True,
        "noClock": True,
        "noClockBudgetNs": budget,
        "noClockBudgetSource": source,
    }


@pytest.mark.parametrize("source", ["params", "status", "diagnose"])
def test_clockless_budget_from_workspace_or_cli(tmp_path, source):
    manifest = {"workspaces": [{"workspace_id": "w", "workspace_path": "w"}]}
    (tmp_path / "project.json").write_text(json.dumps(manifest))
    (tmp_path / "ecc.toml").write_text("[flow]\nno_clock = false\n[design]\nfrequency_mhz = 100\n")
    settings = {"flow": {"no_clock": True}, "design": {"frequency_mhz": 250}}
    if source == "params":
        home = tmp_path / "w/home"
        home.mkdir(parents=True)
        (home / "params.toml").write_text(
            "[flow]\nno_clock = true\n[design]\nfrequency_mhz = 250\n"
        )
    runner = Mock(spec=EccSubprocessRunner)
    runner.run.side_effect = [
        settings.copy() if source == "diagnose" else {},
        settings if source == "status" else [],
        [],
    ]

    result = LocalRead(tmp_path, runner, {}).diagnose({"workspaceId": "w"})
    assert isinstance(result, dict)
    assert (result["noClock"], result["noClockBudgetNs"], result["noClockBudgetSource"]) == (
        True,
        4.0,
        "design.frequency_mhz",
    )


def test_canonical_capability_contract(frontend):
    registry, _ = frontend
    error, capabilities = _call(registry(), "ecc_capabilities", {})
    assert not error
    error, large_budget = _call(
        registry("read-only", "--max-output-bytes", "32768"), "ecc_capabilities", {}
    )
    assert not error
    assert capabilities == large_budget
    published = [spec.describe() for spec, _ in registry().tools.values()]
    assert capabilities["tools"] == [
        {"name": row["name"], "description": row["description"]} for row in published
    ]
    tools = [row for row in published if row["name"] != "ecc_fe_check"]
    assert len(tools) == 28
    # The published ECC/ECC Web tool descriptions form a compatibility contract.
    assert hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest() == (
        "ba59467fbea0040a3d06cbf0893a90200616be39e700a4a2e2e56b615f98d39b"
    )
    assert len(capabilities["playbooks"]) == len(registry().prompts) == 9
    playbook = registry().resources["ecc://playbooks/rtl_sim_and_waveform"]
    assert "## Clockless (`flow.no_clock`) and Frontend Review Handoff" in playbook.text
