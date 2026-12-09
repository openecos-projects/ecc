import json
import stat
import sys
import time
from unittest.mock import Mock, call

import pytest

from ecc_agent.cloud.tools import CloudTools
from ecc_agent.main import _discover, _parser
from ecc_agent.mcp.protocol import RpcError
from ecc_agent.mcp.registry import Registry
from ecc_agent.policy import OutputBudgeter, PolicyTier, json_text
from ecc_agent.tools.schema import CANONICAL_TOOLS
from ecc_agent.tools.tuning.managed import select
from ecc_agent.tools.tuning.planner import plan_space

NAME = "ecc_tune_session"
SPEC = next(spec for spec in CANONICAL_TOOLS if spec.name == NAME)


def test_plan_space_filters_real_catalog_records():
    catalog = [
        {
            "param": "place.target_density",
            "step_scoped": True,
            "applies_to": "placement",
            "type": "float",
            "range": [0.55, 0.6],
        },
        {"param": "cts.skew_bound", "type": "str", "value": "0.08", "range": None},
    ]
    steps = dict.fromkeys(["synthesis", "placement", "cts", "sta"])
    assert plan_space(catalog, steps, {}, {}) == [
        {"placement:place.target_density": 0.55},
        {"cts.skew_bound": 0.06},
        {"placement:place.target_density": 0.6},
        {"cts.skew_bound": 0.07},
        {"cts.skew_bound": 0.09},
        {"cts.skew_bound": 0.1},
        {"cts.skew_bound": 0.05},
    ]


@pytest.mark.parametrize(
    "scope",
    [
        {"applies": "floorplan, placement"},
        {"steps": ["floorplan", "placement"]},
        {"steps": ("floorplan", "placement")},
    ],
)
def test_plan_space_accepts_scope_metadata_variants(scope):
    row = {
        "param": "place.target_density",
        "step_scoped": True,
        "range": [],
        "current_value": "0.550",
        **scope,
    }
    steps = dict.fromkeys(["synthesis", "placement", "sta"])
    assert plan_space([row], steps, {}, {}) == [
        {"placement:place.target_density": value} for value in (0.6, 0.65, 0.5, 0.7, 0.45)
    ]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"action": "start"},
        {"action": "cancel"},
        {"action": "status"},
        {"action": "list", "maxRounds": 6},
        {"action": "list", "maxWallSec": 59},
        {"action": "list", "targets": {"maxDrcCount": True}},
        {"action": "start", "workspaceId": "w", "targets": {"design.frequency_mhz": 50}},
        {"action": "start", "workspaceId": "w", "rtl": "top.v"},
    ],
)
def test_strict_schema(args):
    registry = Registry([(SPEC, dict)], [], [], PolicyTier.CANDIDATE, OutputBudgeter())
    with pytest.raises(RpcError):
        registry.call(NAME, args)


def test_cloud_routes_and_policy():
    client = Mock()
    tools = CloudTools(client, PolicyTier.CANDIDATE)
    payload = {"projectId": "p q", "workspaceId": "base"}
    base = "/api/projects/p%20q"
    for action in ("start", "status", "list", "cancel"):
        args = {
            **payload,
            "action": action,
            "sessionId": "s 1",
            "plannerMode": "managed_llm",
            "objective": "area",
            "from": "placement",
            "to": "harden",
            "targets": {"maxDrcCount": 1},
            "label": "area",
            "maxRounds": 2,
            "enableStagePruning": False,
        }
        expected = PolicyTier.READ_ONLY if action in {"status", "list"} else PolicyTier.CANDIDATE
        assert SPEC.policy_for(args) == expected
        tools.tune_session(args)
    assert client.request.call_args_list == [
        call(
            "POST",
            base + "/workspaces/base/tuning",
            body={
                "plannerMode": "managed_llm",
                "objective": "area",
                "fromStep": "placement",
                "toStep": "harden",
                "targets": {"maxDrcCount": 1},
                "label": "area",
                "budget": {"maxRounds": 2, "enableStagePruning": False},
            },
        ),
        call("GET", base + "/tuning/s%201"),
        call("GET", base + "/tuning", query={"workspaceId": "base"}),
        call("POST", base + "/tuning/s%201/cancel"),
    ]
    with pytest.raises(ValueError, match="projectId"):
        tools.tune_session({"action": "list"})


# Exercise the real asynchronous process boundary with a small ECC CLI double.
# Each invocation uses the same manifest and engineering-snapshot shapes as ECC.
_CLI = """
import json
import sys
from pathlib import Path
args = sys.argv[1:]
root = Path(args[args.index("--project") + 1])
manifest = root / "project.json"
data = json.loads(manifest.read_text())
def save_manifest():
    manifest.write_text(json.dumps(data))
def snapshot(ws, value, state):
    p = root / ws / "home/engineering-snapshot.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"workspaceId": ws, "workspaceRevision": 3,
        "flow": {"steps": [{"name": "sta", "state": state}]},
        "metrics": [{"id": "sta_setup_wns", "value": value, "unit": "ns"}]}))
    tmp.replace(p)
result = []
if args[:2] == ["workspace", "fork"]:
    source, name = args[-2:]
    assert source == "base" and name.startswith("cand_l2_") and "--from=pre_floorplan" in args
    snapshot(name, -9, "Unstart")
    data["workspaces"].append(
        {"workspace_id": name, "workspace_path": name, "source_workspace_id": source})
    save_manifest()
    result = [{"workspace_revision": 1}]
elif args[:2] == ["workspace", "delete"]:
    name = args[-1]
    assert name.startswith("cand_l2_") and "--expected-revision=3" in args
    data["workspaces"] = [r for r in data["workspaces"] if r["workspace_id"] != name]
    save_manifest()
elif args[0] == "status":
    steps = ("synthesis", "pre_floorplan", "placement", "sta")
    result = [{"step": s, "status": "success"} for s in steps]
elif args[0] == "diagnose":
    result = {}
elif args[:2] == ["param", "list"]:
    keys = ("floorplan.core_util", "design.frequency_mhz", "flow.no_clock",
            "geometry.snapshot", "macro.x", "placement:place.target_density")
    result = [{"param": k} for k in keys]
elif args[:2] == ["param", "apply"]:
    name = args[args.index("--workspace")+1]
    assert name.startswith("cand_l2_") and "--set=flow.skip_display_plots=true" in args
    assert all(a.split("=")[1] in {"flow.skip_display_plots", "floorplan.core_util",
               "placement:place.target_density"} for a in args if a.startswith("--set="))
    result = [{"workspace_revision": 2}]
elif args[0] == "run":
    name = args[args.index("--workspace")+1]
    assert name.startswith("cand_l2_") and "--from=pre_floorplan" in args and "--to=sta" in args
    if (root / "pause_after_floorplan").is_file():
        import signal, time
        def stop(*_):
            (root / "stopped").touch()
            sys.exit(1)
        signal.signal(signal.SIGTERM, stop)
        path = root / name / "home/engineering-snapshot.json"
        d = json.loads(path.read_text())
        d["flow"]["steps"].append({"name": "post_floorplan", "state": "Success"})
        d["metrics"].append({"id": "die_area", "value": 200, "unit": "um^2"})
        staged = path.with_suffix(".tmp")
        staged.write_text(json.dumps(d))
        staged.replace(path)
        (root / "active").touch()
        time.sleep(30)
    snapshot(name, 1 if "_r2_" in name else -1, "Success")
else:
    assert args[0] == "log"
print(json.dumps(result))
"""


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_TUNE_PLANNER_BIN", raising=False)
    binary = tmp_path / "ecc-test"
    binary.write_text(f"#!{sys.executable}\n" + _CLI)
    binary.chmod(0o700)
    manifest = {
        "specTargets": {"minSetupWnsNs": 1, "notes": "private"},
        "workspaces": [{"workspace_id": "base", "workspace_path": "base"}],
    }
    (tmp_path / "project.json").write_text(json.dumps(manifest))
    base = tmp_path / "base/home/engineering-snapshot.json"
    base.parent.mkdir(parents=True)
    base.write_text(
        json.dumps(
            {"workspaceId": "base", "metrics": [{"id": "sta_setup_wns", "value": -2, "unit": "ns"}]}
        )
    )

    def invoke(args, policy="candidate", *, error=False):
        _, registry = _discover(
            _parser().parse_args(
                [
                    "--project",
                    str(tmp_path),
                    "--policy",
                    policy,
                    "--ecc-bin",
                    str(binary),
                    "--max-output-bytes",
                    "65536",
                ]
            )
        )
        assert registry is not None
        result = registry.call(NAME, args)
        assert (
            len(json_text({"jsonrpc": "2.0", "id": "x" * 36, "result": result}).encode()) + 1
            <= 16384
        )
        assert result["isError"] == error, result
        content = result["content"]
        assert isinstance(content, list)
        return json.loads(content[0]["text"])

    return invoke, base


def test_approval_lifecycle(local, tmp_path):
    invoke, baseline = local
    before = baseline.read_bytes()
    start = {
        "action": "start",
        "plannerMode": "step_approval",
        "workspaceId": "base",
        "targets": {"minSetupWnsNs": 0},
        "label": '"測試"',
    }
    invoke(start, "read-only", error=True)
    session = invoke(start)
    session_id = session["sessionId"]
    directory = tmp_path / ".ecc_agent_tuning"
    record = directory / (session_id + ".json")
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert "private" not in record.read_text()
    assert session["targets"] == {"minSetupWnsNs": 0}
    assert session["fromStep"] == "pre_floorplan"
    assert session["baselineMetrics"] == {"setupWnsNs": -2}
    assert session["status"] == "awaiting_approval"
    assert session["adoptRequiresConfirmation"]
    winner = session["rounds"][0]["candidates"][1]
    snapshot = tmp_path / winner["workspaceId"] / "home/engineering-snapshot.json"
    data = json.loads(snapshot.read_text())
    data["flow"]["steps"][0]["state"] = "Success"
    data["metrics"][0]["value"] = 0.5
    snapshot.write_text(json.dumps(data))
    status = invoke({"action": "status", "sessionId": session_id}, "read-only")
    assert status["bestMetrics"] == {"setupWnsNs": 0.5}
    assert status["bestCandidateWorkspaceId"] == winner["workspaceId"]
    assert status["effectiveParams"] == winner["params"]
    assert status["goalCheck"] == {"satisfied": True, "checks": {"minSetupWnsNs": True}}
    assert status["bestGoalSatisfied"] and status["candidatesEvaluated"] == 1
    assert invoke({"action": "list", "workspaceId": "base"}, "read-only") == {
        "sessions": [
            {k: status[k] for k in ("sessionId", "workspaceId", "label", "status", "stopReason")}
        ],
        "total": 1,
        "adoptRequiresConfirmation": True,
    }
    assert invoke({"action": "list", "workspaceId": "other"})["sessions"] == []
    cancelled = invoke({"action": "cancel", "sessionId": session_id})
    assert cancelled["status"] == "cancelled" and cancelled["stopReason"] == "user_cancelled"
    assert invoke({"action": "status", "sessionId": session_id}) == cancelled
    assert baseline.read_bytes() == before


def test_worker_completes_multiple_rounds_without_polling_to_advance(local, tmp_path):
    invoke, baseline = local
    before = baseline.read_bytes()
    session = invoke({"action": "start", "workspaceId": "base", "candidatesPerRound": 1})
    record = tmp_path / ".ecc_agent_tuning" / (session["sessionId"] + ".json")
    deadline = time.monotonic() + 30
    while json.loads(record.read_text())["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.1)
    final = invoke({"action": "status", "sessionId": session["sessionId"]}, "read-only")
    assert (
        final["status"],
        final["stopReason"],
        final["candidatesEvaluated"],
        final["roundsCount"],
    ) == ("completed", "goal_satisfied", 2, 2)
    assert final["bestCandidateWorkspaceId"].endswith("_r2_1")
    assert final["rounds"][0]["candidates"][0]["removed"] is True
    assert baseline.read_bytes() == before


def test_guarded_session_paths(local, tmp_path):
    invoke, _ = local
    directory = tmp_path / ".ecc_agent_tuning"
    directory.symlink_to(tmp_path.parent, target_is_directory=True)
    assert "Symbolic" in invoke({"action": "start", "workspaceId": "base"}, error=True)["error"]
    directory.unlink()
    directory.mkdir()
    assert "Invalid" in invoke({"action": "cancel", "sessionId": "../base"}, error=True)["error"]
    (directory / ("a" * 12 + ".json")).symlink_to(tmp_path / "project.json")
    assert "Symbolic" in invoke({"action": "list"}, error=True)["error"]


def test_managed_planner_selects_only_from_shortlist(monkeypatch, tmp_path):
    binary = tmp_path / "planner"
    binary.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "assert json.load(sys.stdin)['count'] == 1\nprint('[1]')"
    )
    binary.chmod(0o700)
    monkeypatch.setenv("ECC_TUNE_PLANNER_BIN", str(binary))
    state = {
        "targets": {},
        "bestMetrics": {},
        "effectiveParams": {},
        "baselineMetrics": {},
        "plannerMode": "managed_llm",
        "objective": "area",
        "rounds": [{}],
    }
    assert select(state, [{"a": 1}, {"b": 2}], 1) == [{"b": 2}]


def test_signoff_evidence_uses_worst_corner_and_report_units(tmp_path):
    from ecc_agent.tools.local_project import LocalProject
    from ecc_agent.tools.tuning.evidence import evidence, goal_check

    (tmp_path / "project.json").write_text(
        json.dumps({"workspaces": [{"workspace_id": "w", "workspace_path": "w"}]})
    )
    report_dir = tmp_path / "w/20_emir_ecc/report"
    report_dir.mkdir(parents=True)
    (report_dir / "ir.rpt").write_text("#voltage #ideal_volt\n0.875 1.0 VDD ( 0, 1 ) M1\n")
    home = tmp_path / "w/home"
    home.mkdir()
    (home / "engineering-snapshot.json").write_text(
        json.dumps(
            {
                "metrics": [
                    {"id": "sta_setup_wns", "value": 1, "unit": "ns"},
                    {"id": "sta_setup_wns", "value": -0.5, "unit": "ns"},
                ],
                "qorSnapshotExtension": {"power": {"totalUw": 1250}},
                "flow": {
                    "steps": [{"name": "emir", "state": "Success", "directory": "20_emir_ecc"}]
                },
            }
        )
    )
    metrics, _, _ = evidence(LocalProject(tmp_path, None), "w")
    assert metrics == {"setupWnsNs": -0.5, "powerMw": 1.25, "irDropMv": 125}
    assert goal_check(metrics, {"maxDieAreaUm2": 42, "minSetupWnsNs": 0}) == {
        "satisfied": False,
        "checks": {"maxDieAreaUm2": None, "minSetupWnsNs": False},
    }


@pytest.mark.parametrize("reason", ["pruned", "user_cancelled", "wall_limit"])
def test_active_run_stops_at_session_boundary(local, tmp_path, reason):
    from ecc_agent.tools.tuning.store import Store

    invoke, _ = local
    (tmp_path / "pause_after_floorplan").touch()
    session = invoke(
        {
            "action": "start",
            "workspaceId": "base",
            "targets": {"maxDieAreaUm2": 100},
            "maxWallSec": 60,
            "maxRounds": 1,
            "candidatesPerRound": 1,
            "enableStagePruning": reason == "pruned",
        }
    )
    session_id = session["sessionId"]
    deadline = time.monotonic() + 15
    while not (tmp_path / "active").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert (tmp_path / "active").exists()
    if reason == "user_cancelled":
        invoke({"action": "cancel", "sessionId": session_id})
    if reason == "wall_limit":
        store = Store(tmp_path)
        with store.locked():
            state = store.load(session_id)
            state["_started"] -= 61
            store.save(state)
    state = session
    while time.monotonic() < deadline:
        state = invoke({"action": "status", "sessionId": session_id}, "read-only")
        if state["stopReason"] and (tmp_path / "stopped").exists():
            break
        time.sleep(0.1)
    assert (tmp_path / "stopped").exists()
    assert state["stopReason"] == ("max_rounds" if reason == "pruned" else reason)
    if reason == "pruned":
        candidate = state["rounds"][0]["candidates"][0]
        assert (candidate["status"], candidate["metrics"]["dieAreaUm2"]) == ("pruned", 200)
        assert state["candidatesEvaluated"] == 1
