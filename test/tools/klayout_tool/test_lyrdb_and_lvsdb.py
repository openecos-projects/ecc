"""Unit tests for KLayout batch CLI, .lyrdb/.lvsdb parsers, and post-harden checklists."""

import json
import os
import stat
from pathlib import Path

import pytest

from chipcompiler.data import (
    EccStep,
    OriginDesign,
    SkippableStepEnum,
    ToolName,
    Workspace,
)
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool.cli import (
    resolve_klayout_bin,
    resolve_klayout_bin_or_none,
    run_klayout_batch,
)
from chipcompiler.tools.klayout_tool.lvsdb import LvsdbReport, parse_lvsdb
from chipcompiler.tools.klayout_tool.lyrdb import LyrdbReport, parse_lyrdb
from chipcompiler.tools.klayout_tool.runner import run_step

_CLEAN_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
  <description>ICS55 DRC</description>
  <top-cell>gcd</top-cell>
  <categories>
    <category><name>M1.W.1</name><description>Min M1 width</description></category>
    <category><name>M1.S.1</name><description>Min M1 spacing</description></category>
  </categories>
  <cells>
    <cell><name>gcd</name></cell>
  </cells>
  <items/>
</report-database>
"""

_DIRTY_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
  <description>ICS55 DRC</description>
  <top-cell>gcd</top-cell>
  <categories>
    <category><name>M1.W.1</name></category>
    <category><name>M1.S.1</name></category>
  </categories>
  <cells>
    <cell><name>gcd</name></cell>
  </cells>
  <items>
    <item><category>'M1.S.1'</category><cell>gcd</cell><values/></item>
    <item><category>'M1.S.1'</category><cell>gcd</cell><values/></item>
    <item><category>M1.W.1</category><cell>gcd</cell><values/></item>
  </items>
</report-database>
"""


def test_parse_lyrdb_clean_ignores_category_declarations(tmp_path):
    path = tmp_path / "clean.lyrdb"
    path.write_text(_CLEAN_LYRDB, encoding="utf-8")

    report = parse_lyrdb(path)

    assert report == LyrdbReport(
        total_violations=0,
        by_category={},
        cell_name="gcd",
        description="ICS55 DRC",
    )


def test_parse_lyrdb_counts_items_by_category(tmp_path):
    path = tmp_path / "dirty.lyrdb"
    path.write_text(_DIRTY_LYRDB, encoding="utf-8")

    report = parse_lyrdb(path)

    assert report == LyrdbReport(
        total_violations=3,
        by_category={"M1.S.1": 2, "M1.W.1": 1},
        cell_name="gcd",
        description="ICS55 DRC",
    )


@pytest.mark.parametrize(
    "content",
    [None, "", "<not-xml", "<other-root/>"],
)
def test_parse_lyrdb_fails_closed_on_missing_empty_or_malformed(tmp_path, content):
    path = tmp_path / "bad.lyrdb"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        parse_lyrdb(path)


def test_parse_lvsdb_fails_closed_on_missing_empty_and_corrupt(tmp_path):
    missing = tmp_path / "missing.lvsdb"
    with pytest.raises(ValueError, match="not found"):
        parse_lvsdb(missing)

    empty = tmp_path / "empty.lvsdb"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        parse_lvsdb(empty)

    corrupt = tmp_path / "corrupt.lvsdb"
    corrupt.write_text("not a valid lvsdb file", encoding="utf-8")
    with pytest.raises(ValueError):
        parse_lvsdb(corrupt)


_LVSDB_TEMPLATE = """#%lvsdb-klayout
J(
 W(TOP)
 U(0.001)
 L(l1 '2/0')
 L(l2 '3/0')
 C(l1 l1 l2)
 C(l2 l1)
 K(RES RES)
 D(D$RES RES
  T(A
   R(l1 (-2000 -500) (1000 1000))
  )
  T(B
   R(l1 (1000 -500) (1000 1000))
  )
 )
 X(TOP
  R((0 0) (4000 1000))
  N(1 I(A)
   R(l1 (0 0) (1000 1000))
   J(l2 A (-500 -500))
  )
  N(2 I(B)
   R(l1 (3000 0) (1000 1000))
   J(l2 B (-500 -500))
  )
{layout_devices} )
)
H(
 K(RES RES)
 X(TOP
  N(1 I(A))
  N(2 I(B))
  P(1 I(A))
  P(2 I(B))
  D(1 RES
   I('1')
   E(R 100)
   E(L 0)
   E(W 0)
   E(A 0)
   E(P 0)
   T(A 1)
   T(B 2)
  )
 )
)
Z(
 X(TOP TOP {circuit_status}
  Z(
   N(1 1 1)
   N(2 2 1)
   P(() 0 1)
   P(() 1 1)
{device_xref}  )
 )
)
"""

_LAYOUT_DEVICE_BLOCK = """  D(1 D$RES
   Y(2000 500)
   E(R 100)
   E(L 2)
   E(W 1)
   E(A 2)
   E(P 6)
   T(A 1)
   T(B 2)
  )
"""


def _write_synthetic_lvsdb(path: Path, *, match: bool, empty_layout: bool = False) -> None:
    pytest.importorskip("klayout.db")
    if empty_layout:
        text = _LVSDB_TEMPLATE.format(
            layout_devices="",
            circuit_status=1,
            device_xref="   D(() 1 2)\n",
        )
    elif match:
        text = _LVSDB_TEMPLATE.format(
            layout_devices=_LAYOUT_DEVICE_BLOCK,
            circuit_status=1,
            device_xref="   D(1 1 1)\n",
        )
    else:
        text = _LVSDB_TEMPLATE.format(
            layout_devices=_LAYOUT_DEVICE_BLOCK,
            circuit_status=5,
            device_xref="   D(1 1 5)\n",
        )
    path.write_text(text, encoding="utf-8")


def test_parse_lvsdb_match_mismatch_and_zero_devices(tmp_path):
    match_db = tmp_path / "match.lvsdb"
    _write_synthetic_lvsdb(match_db, match=True)
    matched = parse_lvsdb(match_db)
    assert isinstance(matched, LvsdbReport)
    assert matched.matched is True
    assert matched.status == "Match"
    assert matched.layout_devices == 1
    assert matched.schematic_devices == 1
    assert matched.mismatched_circuits == []

    mismatch_db = tmp_path / "mismatch.lvsdb"
    _write_synthetic_lvsdb(mismatch_db, match=False)
    mismatched = parse_lvsdb(mismatch_db)
    assert mismatched.matched is False
    assert mismatched.status == "Mismatch"
    assert mismatched.mismatched_circuits == ["TOP"]

    empty_db = tmp_path / "empty_layout.lvsdb"
    _write_synthetic_lvsdb(empty_db, match=True, empty_layout=True)
    zero_dev = parse_lvsdb(empty_db)
    assert zero_dev.matched is False
    assert zero_dev.status == "NothingCompared"
    assert (zero_dev.layout_devices, zero_dev.layout_subcircuits) == (0, 0)


def test_resolve_klayout_bin_and_batch_invocation(tmp_path, monkeypatch):
    monkeypatch.delenv("KLAYOUT_BIN", raising=False)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert resolve_klayout_bin_or_none() is None
    with pytest.raises(FileNotFoundError, match="KLAYOUT_BIN"):
        resolve_klayout_bin()

    fake_bin = tmp_path / "fake_klayout"
    fake_bin.write_text('#!/bin/sh\necho "args:$*"\nexit 0\n', encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("KLAYOUT_BIN", str(fake_bin))

    assert resolve_klayout_bin() == fake_bin
    script = tmp_path / "deck.drc"
    script.write_text("# dummy deck\n", encoding="utf-8")
    log_path = tmp_path / "logs" / "drc.log"

    result = run_klayout_batch(script, {"input": "a.gds", "topcell": "top"}, log_path)
    assert result.returncode == 0
    assert "-b -r" in log_path.read_text(encoding="utf-8")
    assert "-rd input=a.gds" in log_path.read_text(encoding="utf-8")


def test_runner_rejects_a_step_that_is_no_klayout_flow_step(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = EccStep(name="unregistered_klayout_step", tool=ToolName.KLAYOUT.value)

    with pytest.raises(ValueError, match="'unregistered_klayout_step' is not a KLayout flow step"):
        run_step(workspace, step)


def test_post_harden_checklist_fails_closed_without_a_summary(tmp_path):
    drc_dir = tmp_path / "25_gds_drc_klayout"
    (drc_dir / "feature").mkdir(parents=True)
    (drc_dir / "report").mkdir(parents=True)
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = EccStep(name=SkippableStepEnum.GDS_DRC.value, directory=drc_dir)

    missing_items = post_harden_step_checklist_items(workspace, step)
    assert [item["id"] for item in missing_items] == ["qor.gds_drc.clean", "artifact.gds_drc.lyrdb"]
    assert all(item["blocked"] is True for item in missing_items)

    # Write clean summary + non-empty .lyrdb -> passes.
    lyrdb_path = drc_dir / "report" / "gcd_gds_drc.lyrdb"
    lyrdb_path.write_text(_CLEAN_LYRDB, encoding="utf-8")
    (drc_dir / "feature" / "gds_drc.step.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step": "gds_drc",
                "report_lyrdb": "report/gcd_gds_drc.lyrdb",
                "total_violations": 0,
                "clean": True,
            }
        ),
        encoding="utf-8",
    )
    passing_items = post_harden_step_checklist_items(workspace, step)
    assert all(item["state"] == "pass" and item["blocked"] is False for item in passing_items)

    # Non-zero violations -> fails closed.
    (drc_dir / "feature" / "gds_drc.step.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step": "gds_drc",
                "report_lyrdb": "report/gcd_gds_drc.lyrdb",
                "total_violations": 2,
                "clean": False,
            }
        ),
        encoding="utf-8",
    )
    failing_items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in failing_items if item["id"] == "qor.gds_drc.clean")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True
    assert os.fspath(lyrdb_path)


@pytest.mark.parametrize(
    "counts",
    [
        {"net_mismatches": -1, "device_mismatches": 1},
        {"pin_mismatches": True},
        {"layout_devices": True},
        {},
        {"layout_devices": -3},
        {"net_mismatches": None},
        {"pin_mismatches": None},
        {"mismatched_circuits": None},
        {"mismatched_circuits": "gcd"},
        {"subcircuit_mismatches": None},
        {"subcircuit_mismatches": 2},
        {"layout_subcircuits": None},
        {"layout_devices": 0},
        # Black-box mode: no devices, but compared subcircuit instances pass.
        {"layout_devices": 0, "layout_subcircuits": 5, "mode": "blackbox"},
    ],
)
def test_gds_lvs_gate_fails_closed_on_an_invalid_count(tmp_path, counts):
    # The untouched summary is the passing control; every change to it fails.
    expected = "pass" if not counts or counts.get("layout_subcircuits") == 5 else "failed"
    lvs_dir = tmp_path / "28_gds_lvs_klayout"
    (lvs_dir / "feature").mkdir(parents=True)
    (lvs_dir / "report").mkdir(parents=True)
    (lvs_dir / "report" / "gcd.lvsdb").write_text("#%lvsdb-klayout\n", encoding="utf-8")
    summary = {
        "report_lvsdb": "report/gcd.lvsdb",
        "matched": True,
        "layout_devices": 10,
        "net_mismatches": 0,
        "device_mismatches": 0,
        "pin_mismatches": 0,
        "layout_subcircuits": 0,
        "subcircuit_mismatches": 0,
        "mismatched_circuits": [],
        "mode": "transistor",
        **counts,
    }
    # None stands for a key the summary leaves out: a missing count is never 0.
    summary = {key: value for key, value in summary.items() if value is not None}
    (lvs_dir / "feature" / "gds_lvs.step.json").write_text(json.dumps(summary), encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = EccStep(name=SkippableStepEnum.GDS_LVS.value, directory=lvs_dir)

    items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in items if item["id"] == "qor.gds_lvs.clean")
    assert (gate["state"], gate["blocked"]) == (expected, expected == "failed")
