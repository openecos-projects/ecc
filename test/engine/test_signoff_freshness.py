"""Live signoff dependencies, bounded ownership and non-materializing inspection."""

import io
import json
import shutil
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.cli import main as cli
from chipcompiler.data import ADVISORY_FLOW_STEPS, StateEnum, StepEnum, ToolName
from chipcompiler.data.checklist import workspace_checklist_path
from chipcompiler.data.flow.ledger import save_ledger
from chipcompiler.data.handshake import RSP_FILE, load_response, write_response
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import AnalysisData
from chipcompiler.engine.signoff import SignoffPackageOptions, final_gds, freshness, lineage
from chipcompiler.engine.signoff.collector import SignoffPackageCollector
from chipcompiler.engine.signoff.export import (
    SignoffExportError,
    export_signoff_package_archive,
    inspect_signoff_package,
)
from chipcompiler.engine.signoff.freshness import (
    FreshnessFinding,
    SignoffFreshnessVerdict,
    evaluate_signoff_freshness,
)
from chipcompiler.tools.ecc.sta_qor import STA_REPORT_FILENAMES
from test.engine.test_signoff_lineage import (
    _child_workspace,
    _init_project_with_parent,
    _make_bounded_late_stage_child,
)
from test.flow_fixture import publish_response, step_fields
from test.test_signoff_package import _make_engine_flow, _make_signoff_workspace, _write_json


def _accept(root, directory, link):
    accepted = publish_response(root, directory)
    response = load_response(root / directory)
    assert response is not None
    write_response(root / directory, replace(response, design_source=link))
    return accepted


def _signoff_cli(root, *args):
    with redirect_stdout(io.StringIO()) as buf:
        code = cli.run(
            [
                "signoff",
                *args,
                "--json",
                "--project",
                str(root.parent),
                "--workspace",
                root.name,
            ]
        )
    return code, json.loads(buf.getvalue())


def _check(root, profile):
    code, (header, *gates) = _signoff_cli(root, "check", "--profile", profile)
    return (code, header["status"]), {gate["gate"]: gate for gate in gates}


def _snapshot(root: Path):
    return {
        path.relative_to(root): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def _inspect(workspace):
    before = _snapshot(workspace.directory)
    review = inspect_signoff_package(workspace)
    assert _snapshot(workspace.directory) == before
    return review["status"], [detail for risk in review["risks"] for detail in risk["details"]]


def test_missing_rcx_receipt_blocks_both_profiles_inspect_and_export(tmp_path):
    _, root = _init_project_with_parent(tmp_path)
    ws = _make_engine_flow(root).workspace
    dirs = StepDirectories.of(ws)
    rcx = publish_response(root, dirs.name("rcx"))
    sta = publish_response(root, dirs.name("sta"))
    response = load_response(dirs.path("sta"))
    assert response is not None
    write_response(dirs.path("sta"), replace(response, upstream={AnalysisData.PARASITICS: rcx}))
    _accept(root, dirs.name("harden"), sta)
    (dirs.path("rcx") / RSP_FILE).unlink()
    verdict = evaluate_signoff_freshness(root, ws.flow.steps())
    assert verdict == SignoffFreshnessVerdict(
        findings_by_step={
            step: FreshnessFinding(
                step=step,
                step_directory=dirs.name(step),
                blocking=True,
                earliest_breakpoints=("rcx",),
                stale_from=(dirs.name(source),),
                recovery_cmd="ecc run --from rcx",
            )
            for step, source in (("sta", "rcx"), ("harden", "sta"))
        },
        earliest_breakpoints=("rcx",),
        affected_steps=("sta", "harden"),
        blocking_steps=("sta", "harden"),
        recovery_cmd="ecc run --from rcx",
    )
    for profile in ("rtl2gds", "physical_signoff"):
        status, gates = _check(root, profile)
        assert status == (6, "fail")
        assert gates["checklist_ready"]["status"] == "fail"
        for name, reason in {
            "flow_complete": "flow_stale",
            "sta_setup_clean": "sta_stale",
            "sta_hold_clean": "sta_stale",
        }.items():
            gate = gates[name]
            assert (gate["status"], gate["stale"], gate["reason"]) == ("fail", True, reason)
            assert "ecc run --from rcx" in gate["failed_items"][0]
    status, details = _inspect(ws)
    assert status == "blocked"
    reasons = [item["reason"] for item in details if item["kind"] == "freshness"]
    assert len(reasons) == 2
    assert all("sta, harden" in text and "ecc run --from rcx" in text for text in reasons)
    with pytest.raises(SignoffExportError, match=r"freshness\.sta\.stale"):
        export_signoff_package_archive(ws, str(tmp_path / "release.tar.gz"))


def test_replaced_attempt_invalidates_physical_gates_in_flow_order(tmp_path):
    _, root = _init_project_with_parent(tmp_path)
    ws = _make_engine_flow(root).workspace
    dirs = StepDirectories.of(ws)
    routing = publish_response(root, dirs.name("routing"))
    for name in ("drc", "lvs", "filler", "post_route_lec"):
        _accept(root, dirs.name(name), routing)
    assert not evaluate_signoff_freshness(root, ws.flow.steps()).has_blocking_stale
    response = load_response(dirs.path("routing"))
    assert response is not None
    write_response(dirs.path("routing"), replace(response, attempt_id="new-routing"))
    status, gates = _check(root, "physical_signoff")
    assert status == (6, "fail")
    for gate, reason in {
        "drc_clean": "drc_stale",
        "lvs_clean": "lvs_stale",
        "lec_proven": "lec_stale",
        "final_gds_available": "final_gds_stale",
        "final_netlist_available": "artifact_stale",
    }.items():
        result = gates[gate]
        assert (result["status"], result["reason"], result["stale"]) == ("fail", reason, True)
        assert "ecc run --from routing" in result["failed_items"][0]


@pytest.mark.parametrize("name", sorted(ADVISORY_FLOW_STEPS))
def test_advisory_staleness_warns_but_does_not_block_delivery(tmp_path, name):
    _, root = _init_project_with_parent(tmp_path)
    flow = _make_engine_flow(root)
    ws = flow.workspace
    fields = step_fields(name, ToolName.ECC)
    steps = ws.flow.data.get("steps")
    assert steps is not None
    steps.append({"name": name, "state": StateEnum.Success.value, "tool": ToolName.ECC, **fields})
    assert ws.flow.path is not None
    _write_json(ws.flow.path, dict(ws.flow.data))
    rcx = publish_response(root, StepDirectories.of(ws).name("rcx"))
    _accept(root, fields["directory"], rcx)
    (root / rcx.step_directory / RSP_FILE).unlink()
    verdict = evaluate_signoff_freshness(root, ws.flow.steps())
    assert (verdict.affected_steps, verdict.blocking_steps) == ((name,), ())
    result = flow.collect_signoff_package(SignoffPackageOptions(archive=False, materialize=False))
    assert result.ok and result.checklist
    item = next(i for i in result.checklist["checklist"] if i["id"] == f"freshness.{name}.stale")
    assert (item["state"], item["policy"], item["blocked"]) == ("warning", "warn", False)
    assert _inspect(ws)[0] == "attention"
    _, gates = _check(root, "rtl2gds")
    assert gates["flow_complete"]["status"] == "pass"
    checklist = gates["checklist_ready"]
    assert (checklist["status"], checklist["reason"]) == ("unknown", "checklist_attention")
    output = tmp_path / "release.tar.gz"
    export_signoff_package_archive(ws, str(output))
    assert output.is_file()


def test_legacy_and_unrecorded_attempts_are_not_stale_even_with_malformed_rows(tmp_path):
    root = _make_signoff_workspace(tmp_path)
    ws = _make_engine_flow(root).workspace
    dirs = StepDirectories.of(ws)
    clean = SignoffFreshnessVerdict({}, (), (), (), "")
    assert evaluate_signoff_freshness(root, ws.flow.steps()) == clean
    rcx = publish_response(root, dirs.name("rcx"))
    _accept(root, dirs.name("sta"), replace(rcx, attempt_id=None))
    malformed = [None, {"name": []}, {"name": "bad"}, {"name": "broken", "directory": "../x"}]
    records = [*malformed, *ws.flow.steps()]
    assert evaluate_signoff_freshness(root, records) == clean
    _accept(root, dirs.name("sta"), rcx)
    (dirs.path("rcx") / RSP_FILE).unlink()
    assert evaluate_signoff_freshness(root, records).blocking_steps == ("sta",)


def test_changed_inputs_are_unique_and_ordered_by_ledger_not_discovery(tmp_path):
    root = _make_signoff_workspace(tmp_path)
    ws = _make_engine_flow(root).workspace
    dirs = StepDirectories.of(ws)
    routing = publish_response(root, dirs.name("routing"))
    rcx = publish_response(root, dirs.name("rcx"))
    _accept(root, dirs.name("sta"), rcx)
    _accept(root, dirs.name("power_analysis"), routing)
    _accept(root, dirs.name("harden"), rcx)
    for step in ("rcx", "routing"):
        (dirs.path(step) / RSP_FILE).unlink()
    verdict = evaluate_signoff_freshness(root, ws.flow.steps())
    assert verdict.earliest_breakpoints == ("routing", "rcx")
    assert verdict.recovery_cmd == "ecc run --from routing"


def test_harden_child_rejects_leftover_sta_after_parent_rcx_rerun(tmp_path, capsys):
    project, parent = _init_project_with_parent(tmp_path)
    ws = _make_engine_flow(parent).workspace
    dirs = StepDirectories.of(ws)
    rcx = publish_response(parent, dirs.name("rcx"))
    publish_response(parent, dirs.name("sta"))
    sta = load_response(dirs.path("sta"))
    assert sta is not None
    write_response(dirs.path("sta"), replace(sta, upstream={AnalysisData.PARASITICS: rcx}))
    child = _make_bounded_late_stage_child(project, parent, "ws_harden", start="harden")
    shutil.copytree(dirs.path("sta"), child / dirs.name("sta"))
    child_ws = _child_workspace(child)
    assert _inspect(child_ws)[0] != "blocked"

    response = load_response(dirs.path("rcx"))
    assert response is not None
    write_response(dirs.path("rcx"), replace(response, attempt_id="rerun-rcx"))
    assert save_ledger(ws.flow)
    sta_step = ws.flow.get_step("sta")
    assert sta_step and sta_step["state"] == StateEnum.Unstart.value
    context = lineage.resolve_signoff_lineage(child_ws)
    assert "sta" not in context.resolved_steps
    assert [issue.code for issue in context.issues if issue.blocking] == ["lineage_missing_sta"]
    for profile in ("rtl2gds", "physical_signoff"):
        status, gates = _check(child, profile)
        assert status == (6, "fail")
        assert gates["flow_complete"]["reason"] == "lineage_missing_sta"
        assert gates["checklist_ready"]["status"] == "fail"
        for mode in ("setup", "hold"):
            gate = gates[f"sta_{mode}_clean"]
            assert (gate["status"], gate["source"]) == ("unknown", None)
    assert _signoff_cli(child, "inspect")[1][0]["status"] == "blocked"
    output = tmp_path / "blocked.tar.gz"
    args = ["signoff", "export", "-o", str(output), "--plain"]
    assert cli.run([*args, "--project", str(project), "--workspace", child.name]) != 0
    captured = capsys.readouterr()
    assert "provenance.lineage_missing_sta" in captured.out + captured.err
    assert not output.exists()
    result = SignoffPackageCollector(child_ws).collect(
        SignoffPackageOptions(materialize=False, include_debug=True)
    )
    assert "provenance.lineage_missing_sta" in result.missing_required
    assert not any(entry["source"].startswith(f"{dirs.name('sta')}/") for entry in result.copied)
    assert result.checklist is not None
    assert not any(item["step"] == "sta" for item in result.checklist["checklist"])


def test_bounded_check_and_inspect_leave_both_workspaces_untouched(
    tmp_path, monkeypatch, minimal_ics55_pdk_factory
):
    # A writable load must be able to reach logging rather than fail early on PDK validation.
    monkeypatch.setenv("ECC_PDK_ROOT", str(minimal_ics55_pdk_factory(tmp_path / "pdk")))
    project, parent = _init_project_with_parent(tmp_path)
    child = _make_bounded_late_stage_child(project, parent, "ws_harden", start="harden")
    for root in (parent, child):
        (root / "log").mkdir(exist_ok=True)
    before = (_snapshot(parent), _snapshot(child))
    _, gates = _check(child, "physical_signoff")
    assert gates["flow_complete"]["status"] == "pass"
    assert (_snapshot(parent), _snapshot(child)) == before
    code, (header, *_) = _signoff_cli(child, "inspect")
    assert (code, header["package_scope"]) == (0, "bounded_with_lineage")
    assert header["status"] != "blocked"
    assert (_snapshot(parent), _snapshot(child)) == before


def test_bounded_lineage_uses_only_selected_ancestor_steps(tmp_path):
    project, parent = _init_project_with_parent(tmp_path)
    ws = _child_workspace(_make_bounded_late_stage_child(project, parent))
    dirs = StepDirectories.at(parent)
    routing = publish_response(parent, dirs.name("routing"))
    _accept(parent, dirs.name("sta"), routing)
    (dirs.path("routing") / RSP_FILE).unlink()
    assert _inspect(ws)[0] != "blocked"  # STA is owned by the child.
    for step in ("filler", "drc"):
        _accept(parent, dirs.name(step), routing)
    context = lineage.resolve_signoff_lineage(ws)
    verdict = evaluate_signoff_freshness(ws.directory, ws.flow.steps(), lineage=context)
    assert verdict.blocking_steps == ("drc", "filler")
    assert verdict.earliest_breakpoints == ("routing",)
    assert verdict.recovery_cmd == "ecc run --from routing --workspace ws_parent"
    assert {item.workspace_id for item in verdict.findings_by_step.values()} == {parent.name}
    status, details = _inspect(ws)
    assert status == "blocked"
    assert any(item["reason"].endswith(verdict.recovery_cmd) for item in details)
    with pytest.raises(SignoffExportError, match=r"freshness\.filler\.stale"):
        export_signoff_package_archive(ws, str(tmp_path / "child.tar.gz"))


@pytest.mark.parametrize("step", [StepEnum.SYNTHESIS.value, StepEnum.STA.value])
def test_inspect_and_export_agree_on_live_required_resources(tmp_path, step):
    _, root = _init_project_with_parent(tmp_path)
    ws = _make_engine_flow(root).workspace
    directory = StepDirectories.of(ws).path(step)
    if step == StepEnum.SYNTHESIS.value:
        path = next((directory / "output").glob("*.v.gz"))
    else:
        path = next((directory / "report").rglob(STA_REPORT_FILENAMES[0]))
    data = path.read_bytes()
    workspace_checklist_path(root).unlink()
    path.unlink()
    status, details = _inspect(ws)
    assert status == "blocked"
    assert any(
        item["location"] == path.relative_to(root).as_posix() and item["policy"] == "block"
        for item in details
    )
    assert _check(root, "rtl2gds")[1]["checklist_ready"]["status"] == "fail"
    output = tmp_path / "release.tar.gz"
    with pytest.raises(SignoffExportError, match=r"package\."):
        export_signoff_package_archive(ws, str(output))
    assert not output.exists()
    path.write_bytes(data)
    assert not workspace_checklist_path(root).exists()
    assert _inspect(ws)[0] in {"ready", "attention"}
    assert _check(root, "rtl2gds")[1]["checklist_ready"]["status"] != "fail"
    export_signoff_package_archive(ws, str(output))
    assert output.is_file()


def test_check_reuses_lineage_freshness_and_gds_without_writes(tmp_path, monkeypatch):
    _, root = _init_project_with_parent(tmp_path)
    before = _snapshot(root)
    calls = []
    for module, name in (
        (lineage, "_load_project_manifest"),
        (freshness, "stale_steps"),
        (final_gds, "file_digest"),
    ):
        spy = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, spy)
        calls.append(spy)
    _check(root, "physical_signoff")
    assert [spy.call_count for spy in calls] == [1, 1, 1]
    assert _snapshot(root) == before


def test_inspect_minimal_or_blocked_flow_does_not_collect(tmp_path, monkeypatch):
    collect = Mock(side_effect=AssertionError("unexpected package discovery"))
    monkeypatch.setattr(
        "chipcompiler.engine.signoff.collector.SignoffPackageCollector.collect", collect
    )
    assert inspect_signoff_package(SimpleNamespace())["status"] == "blocked"
    ws = _make_engine_flow(_make_signoff_workspace(tmp_path)).workspace
    steps = ws.flow.data.get("steps")
    assert steps
    steps[0]["state"] = StateEnum.Unstart.value
    assert _inspect(ws)[0] == "blocked"
    ws.flow.data["steps"] = []
    assert _inspect(ws)[0] == "blocked"
