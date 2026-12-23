"""Bounded STA consumes declared parasitics before the fork-time RCX snapshot."""

import gzip
import json
import shutil
import tarfile
from dataclasses import replace

import pytest

from chipcompiler.cli import main as cli
from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import StateEnum, load_workspace
from chipcompiler.data.handshake import RSP_FILE, ResponseStatus, load_response, write_response
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import AnalysisData
from chipcompiler.engine.signoff.freshness import evaluate_signoff_freshness
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.snapshot.store import create_engineering_snapshot
from chipcompiler.tools.ecc.spef_io import published_spefs
from test.engine.test_signoff_freshness import _check, _signoff_cli, _snapshot
from test.engine.test_signoff_lineage import _init_project_with_parent
from test.engine.test_signoff_qor_truth import _sta_metrics, _write_metrics
from test.flow_fixture import publish_response
from test.test_signoff_package import _write_json

_PROFILES = ("rtl2gds", "physical_signoff")


def _fork_sta(project, parent):
    assert (
        cli.run(
            [
                "workspace",
                "fork",
                parent.name,
                "ws_sta",
                "--project",
                str(project),
                "--from",
                "sta",
                "--to",
                "harden",
                "--bounded",
                "--plain",
            ]
        )
        == 0
    )
    child = project / "ws_sta"
    # Replace the unstarted step snapshots with completed, local fixture outputs.
    flow = child / "home/flow.json"
    data = json.loads(flow.read_bytes())
    assert [s["name"] for s in data["steps"]] == ["sta", "power_analysis", "harden"]
    for row in data["steps"]:
        row["state"] = StateEnum.Success.value
        directory = row["directory"]
        shutil.rmtree(child / directory)
        shutil.copytree(parent / directory, child / directory)
    _write_json(flow, data)
    _write_json(child / "home/qor_report.json", {"score": 90})
    return child


def _export(child, output):
    return cli.run(
        [
            "signoff",
            "export",
            "-o",
            str(output),
            "--plain",
            "--project",
            str(child.parent),
            "--workspace",
            child.name,
        ]
    )


@pytest.fixture
def parent_workspace(tmp_path, monkeypatch, minimal_ics55_pdk_factory):
    monkeypatch.setenv("ECC_PDK_ROOT", str(minimal_ics55_pdk_factory(tmp_path / "pdk")))
    _, parent = _init_project_with_parent(tmp_path)
    (parent / "origin/gcd.sdc").write_text(SDC_INPUT_TEMPLATE)
    _write_json(parent / "config/db_ecc.json", {"INPUT": {}, "OUTPUT": {}})
    ws = load_workspace(parent)
    _sta_metrics(ws)
    _write_metrics(ws, "lvs", lvs_count=0)
    dirs = StepDirectories.of(ws)
    (dirs.path("harden") / "output/gcd_harden.png").write_bytes(b"image")
    return ws


def _complete_child(ws, evidence, *, rcx_content=b"SPEF A", resolve_from_parent=False):
    parent = ws.directory
    rcx = StepDirectories.of(ws).path("rcx")
    (spef,) = published_spefs(rcx / "output")
    spef.write_bytes(rcx_content)
    link = publish_response(parent, rcx.name) if evidence != "legacy" else None
    create_engineering_snapshot(ws, workspace_id=parent.name)
    child = _fork_sta(parent.parent, parent)
    if resolve_from_parent:
        # Simulate pre-#689 bounded provenance where lineage packages parent/rcx_ecc
        # while the fork-time local rcx_ecc snapshot remains the consumed input.
        prov_path = child / "home/upstream_provenance.json"
        prov = json.loads(prov_path.read_bytes())
        inherited_steps = prov.get("inherited_steps")
        if isinstance(inherited_steps, dict):
            inherited_steps.pop("rcx", None)
        _write_json(prov_path, prov)
    dirs = StepDirectories.at(child)
    if evidence in {"both", "accepted"}:
        assert link is not None
        sta = dirs.path("sta")
        publish_response(child, sta.name)
        response = load_response(sta)
        assert response is not None
        write_response(sta, replace(response, upstream={AnalysisData.PARASITICS: link}))
        if evidence == "accepted":
            (dirs.path("rcx") / RSP_FILE).unlink()
    return child, rcx, spef


def _change_parent(rcx, spef, change):
    if change in {"rerun", "attempt", "failed"}:
        receipt = load_response(rcx)
        assert receipt is not None
        if change == "failed":
            receipt = replace(receipt, status=ResponseStatus.FAILED)
        else:
            receipt = replace(receipt, attempt_id="new-rcx")
        write_response(rcx, receipt)
    elif change == "missing":
        (rcx / RSP_FILE).unlink()
    elif change == "invalid":
        (rcx / RSP_FILE).write_text("{")
    elif change == "set":
        spef.with_name("additional.spef").write_bytes(b"SPEF A")
    elif change == "ambiguous":
        spef.with_suffix(".spef.gz").write_bytes(gzip.compress(b"SPEF B"))
    if change in {"rerun", "content", "gzip"}:
        # A rerun publishes a new inode; the inherited file may be a hardlink.
        spef.unlink()
        spef.write_bytes(gzip.compress(b"SPEF B") if change == "gzip" else b"SPEF B")


def _assert_ready(tmp_path, parent, child, spef):
    before = _snapshot(parent), _snapshot(child)
    for profile in _PROFILES:
        assert _check(child, profile)[0] == (0, "pass")
    assert _signoff_cli(child, "inspect")[1][0]["status"] == "ready"
    clean = tmp_path / "clean.tar.gz"
    assert _export(child, clean) == 0
    with tarfile.open(clean) as package:
        member = package.extractfile(f"gcd_signoff_package/final/timing/spef/{spef.name}")
        assert member and member.read() == spef.read_bytes()
    assert (_snapshot(parent), _snapshot(child)) == before


def _fork_with_declared_spef(ws, rcx_content):
    declared = ws.directory / "origin/declared.spef.gz"
    declared.write_bytes(gzip.compress(b"SPEF A"))
    ws.pdk.spef = declared
    child, rcx, spef = _complete_child(ws, "inherited", rcx_content=rcx_content)
    assert load_workspace(child, read_only=True).pdk.spef == child / "origin" / declared.name
    inherited = child / rcx.name / "output" / spef.name
    assert inherited.read_bytes() == spef.read_bytes() == rcx_content
    return child, rcx, spef


def test_bounded_sta_blocks_packaging_rcx_instead_of_declared_spef(tmp_path, parent_workspace):
    parent = parent_workspace.directory
    child, _, _ = _fork_with_declared_spef(parent_workspace, b"SPEF B")
    before = _snapshot(parent), _snapshot(child)
    for profile in _PROFILES:
        status, gates = _check(child, profile)
        assert status == (6, "fail")
        assert "Declared SPEF" in gates["sta_setup_clean"]["failed_items"][0]
    assert _signoff_cli(child, "inspect")[1][0]["status"] == "blocked"
    output = tmp_path / "blocked.tar.gz"
    assert _export(child, output) != 0
    assert not output.exists()
    assert (_snapshot(parent), _snapshot(child)) == before


def test_bounded_sta_accepts_matching_declared_spef_over_stale_copy(tmp_path, parent_workspace):
    child, rcx, spef = _fork_with_declared_spef(parent_workspace, b"SPEF A")
    _change_parent(rcx, spef, "attempt")
    _assert_ready(tmp_path, parent_workspace.directory, child, spef)


def test_bounded_sta_with_retained_rcx_stays_isolated_from_parent_rerun(tmp_path, parent_workspace):
    parent = parent_workspace.directory
    child, rcx, spef = _complete_child(parent_workspace, "both", rcx_content=b"SPEF A")
    _change_parent(rcx, spef, "rerun")
    assert spef.read_bytes() == b"SPEF B"
    retained = published_spefs(StepDirectories.at(child).path("rcx") / "output")[0]
    assert retained.read_bytes() == b"SPEF A"
    _assert_ready(tmp_path, parent, child, retained)


@pytest.mark.parametrize(
    ("evidence", "change"),
    [
        ("both", "rerun"),
        ("both", "content"),
        ("inherited", "attempt"),
        ("accepted", "attempt"),
        ("accepted", "missing"),
        ("inherited", "failed"),
        ("inherited", "invalid"),
        ("legacy", "content"),
        ("legacy", "set"),
        ("legacy", "ambiguous"),
        ("legacy", "gzip"),
    ],
)
def test_bounded_sta_requires_same_rcx_for_gates_and_archive(
    tmp_path, parent_workspace, capsys, evidence, change
):
    parent = parent_workspace.directory
    child, rcx, spef = _complete_child(parent_workspace, evidence, resolve_from_parent=True)
    if change == "gzip":
        spef.unlink()
        spef = spef.with_suffix(".spef.gz")
        spef.write_bytes(gzip.compress(b"SPEF A"))

    _assert_ready(tmp_path, parent, child, spef)
    _change_parent(rcx, spef, change)
    inherited = StepDirectories.at(child).path("rcx")
    assert published_spefs(inherited / "output")[0].read_bytes() == b"SPEF A"

    before = _snapshot(parent), _snapshot(child)
    workspace = load_workspace(child, read_only=True)
    verdict = evaluate_signoff_freshness(
        child, workspace.flow.steps(), lineage=resolve_signoff_lineage(workspace)
    )
    assert verdict.earliest_breakpoints == ("rcx",)
    expected = ("sta",) if evidence == "accepted" else ("sta", "power_analysis", "harden")
    assert verdict.blocking_steps == expected
    for profile in _PROFILES:
        status, gates = _check(child, profile)
        assert status == (6, "fail")
        assert gates["checklist_ready"]["status"] == "fail"
        for name in ("flow_complete", "sta_setup_clean", "sta_hold_clean"):
            gate = gates[name]
            assert (gate["status"], gate["stale"]) == ("fail", True)
            reason = gate["failed_items"][0]
            assert f"{parent.name}/{rcx.name}" in reason
            assert "new bounded fork" in reason and "ecc run --from sta" in reason
    assert _signoff_cli(child, "inspect")[1][0]["status"] == "blocked"
    blocked = tmp_path / "blocked.tar.gz"
    assert _export(child, blocked) != 0
    captured = capsys.readouterr()
    message = captured.out + captured.err
    assert "freshness.sta.stale" in message and "new bounded fork" in message
    assert not blocked.exists()
    assert (_snapshot(parent), _snapshot(child)) == before
