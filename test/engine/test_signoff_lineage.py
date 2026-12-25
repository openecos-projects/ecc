"""Tests for Phase 1 continuation signoff, Phase 2 lineage resolution, and handoff scopes."""

import json
import shutil
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import OriginDesign, StateEnum, Workspace, load_workspace
from chipcompiler.data.step import StepDirectories
from chipcompiler.engine.signoff import SignoffPackageCollector, SignoffPackageOptions
from chipcompiler.engine.signoff.lec_evidence import evaluate_post_route_lec
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.workspace.paths import replace_path_prefix, rewrite_workspace_json_paths
from chipcompiler.engine.workspace.provenance import (
    build_upstream_provenance,
    read_upstream_provenance,
    write_upstream_provenance,
)
from chipcompiler.project import mutate_project_manifest
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from test.flow_fixture import publish_response, step_fields
from test.test_signoff_package import (
    _bind_post_route_lec,
    _make_signoff_workspace,
    _write_json,
)


def _init_project_with_parent(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    assert cli_main.run(["init", str(project), "--design-name", "gcd"]) == 0
    parent_src = _make_signoff_workspace(tmp_path)
    parent_dir = project / "ws_parent"
    shutil.move(str(parent_src), str(parent_dir))
    rewrite_workspace_json_paths(
        parent_dir, lambda val: replace_path_prefix(val, str(parent_src), str(parent_dir))
    )
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "ws_parent",
            "workspace_path": str(parent_dir),
        },
    )
    return project, parent_dir


def _make_bounded_late_stage_child(project: Path, parent_dir: Path, name: str = "ws_rcx") -> Path:
    child_dir = project / name
    (child_dir / "home").mkdir(parents=True)
    (child_dir / "origin").mkdir(parents=True)
    shutil.copytree(parent_dir / "config", child_dir / "config")
    shutil.copy2(parent_dir / "home" / "params.toml", child_dir / "home" / "params.toml")
    shutil.copy2(parent_dir / "origin" / "gcd.sdc", child_dir / "origin" / "gcd.sdc")
    shutil.copy2(
        parent_dir / "filler_ecc" / "output" / "gcd_filler.v.gz",
        child_dir / "origin" / "gcd_filler.v.gz",
    )
    shutil.copy2(
        parent_dir / "filler_ecc" / "output" / "gcd_filler.def.gz",
        child_dir / "origin" / "gcd_filler.def.gz",
    )
    for step_dir in ("rcx_ecc", "sta_ecc", "power_analysis_ecc", "harden_ecc"):
        shutil.copytree(parent_dir / step_dir, child_dir / step_dir)
    (child_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": step,
                        "tool": "ecc",
                        "state": StateEnum.Success.value,
                        **step_fields(step, "ecc"),
                    }
                    for step in ("rcx", "sta", "power_analysis", "harden")
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (child_dir / "home" / "checklist.json").write_text(
        json.dumps({"schema_version": 3, "kind": "signoff_checklist", "checklist": []}),
        encoding="utf-8",
    )
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": name,
            "workspace_path": str(child_dir),
            "source_workspace_id": parent_dir.name,
            "branch_from": {"source_workspace_id": parent_dir.name, "source_step": "rcx"},
        },
    )
    return child_dir


def _child_workspace(child_dir: Path) -> Workspace:
    ws = Workspace(directory=child_dir)
    ws.design = OriginDesign(
        name="gcd",
        top_module="gcd",
        origin_verilog=child_dir / "origin" / "gcd_filler.v.gz",
        origin_def=child_dir / "origin" / "gcd_filler.def.gz",
    )
    ws.pdk.sdc = child_dir / "origin" / "gcd.sdc"
    ws.config = {
        "db": child_dir / "config" / "db_ecc.json",
        "rcx": child_dir / "config" / "rcx_ecc.json",
        "sta": child_dir / "config" / "sta_ecc.json",
    }
    ws.flow.path = child_dir / "home" / "flow.json"
    ws.flow.data = json.loads(ws.flow.path.read_text(encoding="utf-8"))
    return ws


@pytest.fixture
def physical_workspace(tmp_path):
    """A registered, exportable workspace with all physical CLI gates rated."""
    _, root = _init_project_with_parent(tmp_path)
    _rate_physical_gates(root)
    return root


def _rate_physical_gates(root):
    dirs = StepDirectories.at(root)
    for name, counts in {
        "drc": ["drc_count"],
        "lvs": ["lvs_count"],
        "sta": ["sta_setup_violation_count", "sta_hold_violation_count"],
    }.items():
        if name not in dirs.by_step:
            continue
        _write_json(
            dirs.path(name) / "analysis/qor_metrics.json",
            {
                "schema_version": 3,
                "step": name,
                "tool": "ecc",
                "status": "success",
                "metrics": [{"id": key, "value": 0, "unit": "count"} for key in counts],
            },
        )
    from chipcompiler.engine.step.chain import iter_workspace_steps
    from chipcompiler.tools.ecc.signoff_checklist import refresh_step_checklist

    ws = load_workspace(root, read_only=True)
    harden = next(step for row, step in iter_workspace_steps(ws) if row["name"] == "harden")
    assert harden is not None
    assert refresh_step_checklist(ws, harden)
    _write_json(root / "home/qor_report.json", {"score": 90})


def _check_cli(root, capsys, profile="physical_signoff", *options):
    capsys.readouterr()
    rc = cli_main.run(
        [
            "signoff",
            "check",
            "--project",
            str(root.parent),
            "--workspace",
            root.name,
            "--profile",
            profile,
            *options,
            "--json",
        ]
    )
    records = json.loads(capsys.readouterr().out)
    return rc, {item["gate"]: item for item in records if "gate" in item}


def _check_consumers(root, capsys, expected, *, resolve_lineage=True):
    from chipcompiler.engine import EngineFlow

    options = [] if resolve_lineage else ["--no-resolve-lineage"]
    rc, gates = _check_cli(root, capsys, "physical_signoff", *options)
    gate = gates["lec_proven"]
    assert (rc, gate["status"], gate["reason"], gate["stale"]) == {
        "proven": (0, "pass", "lec_proven", False),
        "stale": (6, "fail", "lec_stale", True),
        "unavailable": (7, "unknown", "lec_evidence_unavailable", False),
        "not_required": (0, "unknown", "lec_not_required", False),
    }[expected], gates
    assert gate["required"] is (expected != "not_required")
    ws = load_workspace(root, read_only=True)
    checklist = rebuild_home_checklist(ws, persist=False, resolve_lineage=resolve_lineage)
    items = {item["id"]: item for item in checklist["checklist"]}
    blocked = expected not in {"proven", "not_required"}
    if expected == "not_required":
        assert "artifact.post_route_lec.result" not in items
    else:
        assert items["artifact.post_route_lec.result"]["blocked"] is blocked

    assert (checklist["status"] == "blocked") is blocked
    result = EngineFlow(ws).collect_signoff_package(
        SignoffPackageOptions(materialize=False, archive=False, resolve_lineage=resolve_lineage)
    )
    assert result.ok == (not blocked), result.missing_required
    assert any(issue.label == "lec.result" and issue.required for issue in result.issues) is blocked
    return gates


def _prove_filler(root):
    path = root / "home/flow.json"
    flow = json.loads(path.read_text())
    lec = next(s for s in flow["steps"] if s["name"] == "post_route_lec")
    lec.pop("input_step", None)
    _write_json(path, flow)
    dirs = StepDirectories.at(root)
    gate = dirs.path("filler") / "output/gcd_filler.v.gz"
    _bind_post_route_lec(root, dirs.path("synthesis") / "output/gcd_synthesis.v.gz", gate)
    return gate


def test_one_byte_gate_change_and_reproof(physical_workspace, capsys):
    root = physical_workspace
    gate = _prove_filler(root)
    gate.write_bytes(b"D" + gate.read_bytes()[1:])
    gates = _check_consumers(root, capsys, "stale")
    assert gates["final_netlist_available"]["status"] == "pass"
    _prove_filler(root)
    _check_consumers(root, capsys, "proven")


@pytest.mark.parametrize("change", ["mutate", "delete", "same_content_other_path"])
def test_relative_golden_remains_required_outside_workspace(
    physical_workspace, tmp_path, monkeypatch, capsys, change
):
    root = physical_workspace
    dirs = StepDirectories.at(root)
    golden = root / "origin/golden_gcd.v"
    golden.write_bytes(b"golden")
    flow = json.loads((root / "home/flow.json").read_text())
    flow["steps"][0]["info"] = {"golden_verilog": str(golden.relative_to(root))}
    _write_json(root / "home/flow.json", flow)
    gate = dirs.path("lvs") / "output/gcd_lvs.v.gz"
    _bind_post_route_lec(root, golden, gate)
    result = next((dirs.path("post_route_lec") / "output").glob("*_result.json"))
    proof = json.loads(result.read_text())
    for key in ("golden_verilog", "gate_verilog"):
        proof[key] = str(Path(proof[key]).relative_to(root))
    _write_json(result, proof)
    # Force a live checklist rather than relying on the saved home snapshot.
    monkeypatch.chdir(root)
    rtl = _check_cli(root, capsys, "rtl2gds", "--no-resolve-lineage")
    physical = _check_cli(root, capsys)
    monkeypatch.chdir(tmp_path)
    assert _check_cli(root, capsys, "rtl2gds", "--no-resolve-lineage") == rtl
    assert rtl[1]["checklist_ready"]["status"] != "fail"  # advisory items may need attention
    assert _check_cli(root, capsys) == physical
    _check_consumers(root, capsys, "proven")
    if change == "mutate":
        golden.write_bytes(b"GOLDEN")
    elif change == "delete":
        golden.unlink()
        assert load_workspace(root, read_only=True).design.golden_verilog == golden
    else:
        other = root / "other.v"
        shutil.copyfile(golden, other)
        _write_json(result, {**proof, "golden_verilog": other.name})
    _check_consumers(root, capsys, "stale")


def test_step_golden_and_lvs_override_require_matching_export(physical_workspace, capsys):
    root = physical_workspace
    dirs = StepDirectories.at(root)
    golden = root / "override.v"
    golden.write_bytes(b"override")
    flow = json.loads((root / "home/flow.json").read_text())
    flow["steps"][0]["info"] = {"golden_verilog": "default.v"}
    (root / "default.v").write_bytes(b"default")
    lec = next(s for s in flow["steps"] if s["name"] == "post_route_lec")
    lec["info"] = {"golden_verilog": golden.name}
    _write_json(root / "home/flow.json", flow)
    _bind_post_route_lec(root, golden, dirs.path("lvs") / "output/gcd_lvs.v.gz")
    _check_consumers(root, capsys, "proven")
    (dirs.path("filler") / "output/gcd_filler.v.gz").write_bytes(b"changed")
    assert _check_cli(root, capsys)[0] == 0
    ws = load_workspace(root, read_only=True)
    result = SignoffPackageCollector(ws).collect(SignoffPackageOptions(archive=False))
    assert not result.ok
    assert [issue.reason for issue in result.issues if issue.required] == [
        "Final netlist differs from the LEC-proven gate netlist"
    ]


def test_inherited_proof_is_bound_to_frozen_target_and_read_only(physical_workspace, capsys):
    parent = physical_workspace
    _prove_filler(parent)
    child = _make_bounded_late_stage_child(parent.parent, parent)

    def snapshot():
        return {p: p.stat().st_mtime_ns for p in parent.rglob("*")}

    before = snapshot()
    gates = _check_consumers(child, capsys, "proven")
    assert snapshot() == before
    for name in ("lec_proven", "final_netlist_available"):
        assert gates[name]["source"].startswith(f"{parent.name}/")
    flow = json.loads((child / "home/flow.json").read_text())
    flow["steps"][0]["info"] = {"golden_verilog": "local.v"}
    _write_json(child / "home/flow.json", flow)
    (child / "local.v").write_bytes(b"different golden")
    _check_consumers(child, capsys, "stale")


def test_inherited_proof_must_match_ancestor_input_path(physical_workspace, capsys):
    parent = physical_workspace
    gate = _prove_filler(parent)
    child = _make_bounded_late_stage_child(parent.parent, parent)
    # A proof for a byte-for-byte copy is not a proof for the owner's wired gate.
    copy = parent / "other.v.gz"
    shutil.copyfile(gate, copy)
    synthesis = StepDirectories.at(parent).path("synthesis") / "output/gcd_synthesis.v.gz"
    _bind_post_route_lec(parent, synthesis, copy)
    gates = _check_consumers(child, capsys, "stale")
    assert gates["final_netlist_available"]["source"] == f"{parent.name}/{copy.name}"


@pytest.mark.parametrize(
    "state", [None, StateEnum.Skipped, StateEnum.Incomplete, StateEnum.Unstart, StateEnum.Ongoing]
)
def test_nearest_declaration_after_filler_rerun(physical_workspace, capsys, state):
    parent = physical_workspace
    project = parent.parent
    _prove_filler(parent)
    dirs = StepDirectories.at(parent)
    middle = _make_bounded_late_stage_child(project, parent, "ws_filler")
    for suffix in ("v.gz", "def.gz"):
        routing = dirs.path("routing") / "output" / f"gcd_routing.{suffix}"
        routing.parent.mkdir(exist_ok=True)
        routing.write_bytes(b"routing")
        shutil.copyfile(routing, middle / "origin" / f"gcd_filler.{suffix}")
    filler = dirs.path("filler")
    shutil.copytree(filler, middle / filler.name)
    (middle / filler.name / "output/gcd_filler.v.gz").write_bytes(b"rerun F2")
    flow = json.loads((middle / "home/flow.json").read_text())
    flow["steps"].insert(
        0, {"name": "filler", "tool": "ecc", "state": "Success", **step_fields("filler", "ecc")}
    )
    if state:
        flow["steps"].insert(
            1,
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": state.value,
                **step_fields("post_route_lec", "kepler_formal"),
            },
        )
    _write_json(middle / "home/flow.json", flow)
    child = _make_bounded_late_stage_child(project, middle)
    ws = load_workspace(child, read_only=True)
    lineage = resolve_signoff_lineage(ws)
    assert not lineage.issues
    verdict = evaluate_post_route_lec(child, workspace=ws, lineage=lineage)
    if state is None:
        assert verdict.proof_root == parent
        _check_consumers(middle, capsys, "stale")
        _check_consumers(child, capsys, "stale")
    elif state == StateEnum.Skipped:
        assert not verdict.required
        _check_consumers(child, capsys, "not_required")
    else:
        assert lineage.resolved_steps["post_route_lec"].state == state.value
        assert verdict.required and verdict.proof_root == middle
        _check_consumers(child, capsys, "unavailable")


def _fork_and_complete(parent, pdk, state, forks):
    from chipcompiler.data import save_parameter
    from chipcompiler.data.workspace import init_workspace_config
    from chipcompiler.engine.snapshot.store import create_engineering_snapshot

    # Fork needs production tool configs; retain the fixture's signoff corner matrix.
    ws = load_workspace(parent, read_only=True)
    ws.parameters.data.update(pdk_root=str(pdk), frequency_max=100)
    assert save_parameter(ws.parameters)
    lec_step = ws.flow.get_step("post_route_lec")
    assert lec_step is not None
    lec_step["state"] = state.value
    assert ws.flow.path is not None
    _write_json(ws.flow.path, dict(ws.flow.data))
    assert ws.pdk.sdc is not None
    ws.pdk.sdc.unlink()
    configs = pdk.parent / "signoff_configs"
    (parent / "config").rename(configs)
    ws = load_workspace(parent)
    init_workspace_config(ws)
    create_engineering_snapshot(ws, workspace_id=parent.name)

    project = parent.parent
    for source, target, args in forks:
        command = ["workspace", "fork", source.name, target.name, "--project", str(project)]
        assert cli_main.run([*command, *args]) == 0
        # Supply only the rerun outputs; the fork owns the ledger range, origin and provenance.
        derived = load_workspace(target, read_only=True)
        for step in derived.flow.steps():
            if step["state"] != StateEnum.Unstart.value:
                continue
            directory = step["directory"]
            shutil.rmtree(target / directory)
            shutil.copytree(parent / directory, target / directory)
            if step["name"] == "rcx":
                publish_response(target, directory)
            if step["name"] == "post_route_lec":
                dirs = StepDirectories.at(target)
                _bind_post_route_lec(
                    target,
                    dirs.path("synthesis") / "output/gcd_synthesis.v.gz",
                    dirs.path("lvs") / "output/gcd_lvs.v.gz",
                )
            step["state"] = StateEnum.Success.value
        assert derived.flow.path is not None
        _write_json(derived.flow.path, dict(derived.flow.data))
    for _, child, _ in forks:
        for name in ("sta_ecc.json", "rcx_ecc.json"):
            shutil.copy2(configs / name, child / "config")


def test_bounded_synthesis_retry_uses_local_proof(
    physical_workspace, minimal_ics55_pdk_factory, tmp_path, capsys
):
    parent = physical_workspace
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    bounded, retry = parent.parent / "bounded", parent.parent / "retry"
    forks = [
        (parent, bounded, ["--from", "synthesis", "--to", "harden", "--bounded"]),
        (bounded, retry, ["--from", "synthesis"]),
    ]
    _fork_and_complete(parent, pdk, StateEnum.Success, forks)
    for child in (bounded, retry):
        # Restarting at synthesis has no upstream physical handoff to seal.
        assert read_upstream_provenance(child) is None
        ws = load_workspace(child, read_only=True)
        lineage = resolve_signoff_lineage(ws)
        assert (lineage.package_scope, lineage.issues) == ("full_rtl2gds", ())
        assert evaluate_post_route_lec(child, workspace=ws, lineage=lineage).proof_root == child
        _check_consumers(child, capsys, "proven")


def _fork_bounded_branches(parent, pdk, state):
    project = parent.parent
    bounded, direct = project / "bounded", project / "direct"
    restarted, continued, reset = project / "restarted", project / "continued", project / "reset"
    forks = [
        (parent, bounded, ["--from", "rcx", "--to", "harden", "--bounded"]),
        (bounded, direct, ["--from", "harden"]),
        (bounded, restarted, ["--from", "rcx"]),
        (restarted, continued, ["--from", "harden"]),
        (continued, reset, []),
    ]
    _fork_and_complete(parent, pdk, state, forks)
    origin = read_upstream_provenance(bounded)
    reset_prov = read_upstream_provenance(reset)
    assert origin is not None and reset_prov is not None
    assert read_upstream_provenance(restarted) == origin
    assert reset_prov["lineage_chain"] == origin["lineage_chain"]
    return {direct: bounded, restarted: None, continued: restarted, reset: None}


@pytest.mark.parametrize(
    "state, expected",
    [
        (StateEnum.Incomplete, "unavailable"),
        (StateEnum.Success, "proven"),
        (StateEnum.Skipped, "not_required"),
    ],
)
def test_bounded_then_continued_lec_owner(
    physical_workspace, minimal_ics55_pdk_factory, tmp_path, capsys, state, expected
):
    parent = physical_workspace
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    branches = _fork_bounded_branches(parent, pdk, state)
    for child, rcx_owner in branches.items():
        ws = load_workspace(child, read_only=True)
        lineage = resolve_signoff_lineage(ws)
        if rcx_owner:
            assert lineage.inherited_steps["rcx"]["source_workspace_id"] == rcx_owner.name
        verdict = evaluate_post_route_lec(child, workspace=ws, lineage=lineage)
        assert verdict.status == expected
        assert verdict.required is (state != StateEnum.Skipped)
        if verdict.required:
            assert verdict.proof_root == parent
        _check_consumers(child, capsys, expected)
    if state == StateEnum.Success:
        # Change the proof input, not the filler handoff verified by lineage.
        (StepDirectories.at(parent).path("lvs") / "output/gcd_lvs.v.gz").write_bytes(b"changed")
        for child in branches:
            _check_consumers(child, capsys, "stale")


def test_legacy_continuation_recovers_bounded_handoff_on_reset(
    physical_workspace, minimal_ics55_pdk_factory, tmp_path, capsys
):
    from chipcompiler.engine.workspace.derive import derive_workspace

    parent = physical_workspace
    project = parent.parent
    bounded, legacy = project / "bounded", project / "legacy"
    _fork_and_complete(
        parent,
        minimal_ics55_pdk_factory(tmp_path / "pdk"),
        StateEnum.Success,
        [
            (parent, bounded, ["--from", "rcx", "--to", "harden", "--bounded"]),
            (bounded, legacy, ["--from", "sta"]),
        ],
    )
    # Older continuations recorded the restart hop instead of the physical handoff.
    ws = load_workspace(legacy, read_only=True)
    provenance = build_upstream_provenance(
        ws,
        mode="continuation",
        source_workspace_id=bounded.name,
        source_workspace_path=bounded,
        branch_step="sta",
        entry_step="sta",
        end_step="harden",
        inherited_step_names=["rcx"],
        prior_provenance=read_upstream_provenance(bounded),
    )
    write_upstream_provenance(legacy, provenance)
    _check_consumers(legacy, capsys, "proven")
    reset = derive_workspace(legacy, project / "reset")
    lineage = resolve_signoff_lineage(reset)
    assert not lineage.issues
    assert lineage.resolved_steps["post_route_lec"].workspace_dir == parent


@pytest.mark.parametrize("resolve_lineage", [False, True])
def test_bounded_then_continued_unresolved_owner_blocks(
    physical_workspace, minimal_ics55_pdk_factory, tmp_path, capsys, resolve_lineage
):
    parent = physical_workspace
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    branches = _fork_bounded_branches(parent, pdk, StateEnum.Success)
    if resolve_lineage:
        shutil.rmtree(parent)
    for child in branches:
        ws = load_workspace(child, read_only=True)
        lineage = resolve_signoff_lineage(ws, resolve_lineage=resolve_lineage)
        verdict = evaluate_post_route_lec(child, workspace=ws, lineage=lineage)
        assert (verdict.required, verdict.status) == (True, "unavailable")
        _check_consumers(child, capsys, "unavailable", resolve_lineage=resolve_lineage)


def test_harden_cannot_inherit_filler_proof_for_routing_entry(physical_workspace, capsys):
    parent = physical_workspace
    _prove_filler(parent)
    child = _make_bounded_late_stage_child(parent.parent, parent)
    flow = json.loads((child / "home/flow.json").read_text())
    flow["steps"] = [step for step in flow["steps"] if step["name"] == "harden"]
    _write_json(child / "home/flow.json", flow)
    routing = StepDirectories.at(parent).path("routing") / "output/gcd_routing.v.gz"
    routing.parent.mkdir(exist_ok=True)
    routing.write_bytes(b"routing")
    shutil.copyfile(routing, child / "origin/gcd_filler.v.gz")
    lineage = resolve_signoff_lineage(load_workspace(child, read_only=True))
    assert lineage.has_blocking_issues and lineage.issues[0].code == "lineage_digest_mismatch"
    assert _check_cli(child, capsys)[1]["lec_proven"]["reason"] == "lec_evidence_unavailable"
