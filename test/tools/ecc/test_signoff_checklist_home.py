import json
from typing import Any

import pytest

from chipcompiler.data import (
    Checklist,
    ChecklistState,
    EccStep,
    OriginDesign,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.tools.ecc.signoff_checklist import (
    _flow_items,
    _workspace_items,
    rebuild_home_checklist,
    refresh_step_checklist,
)
from chipcompiler.utility import file_digest
from test.flow_fixture import step_fields


def _rtl_item(workspace):
    return next(
        item for item in _workspace_items(workspace) if item["id"] == "provenance.initial.rtl"
    )


def _passing_rtl_item(path):
    return {
        "id": "provenance.initial.rtl",
        "step": "workspace",
        "category": "provenance",
        "owner": "checklist",
        "policy": "block",
        "state": "pass",
        "blocked": False,
        "title": "Initial RTL",
        "summary": "Current output is present and non-empty.",
        "source": {"kind": "provenance", "path": path},
        "evidence": [{"kind": "provenance", "path": path}],
    }


def test_initial_rtl_prefers_configured_filelist_over_verilog_placeholder(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.f").write_text("gcd.sv\n", encoding="utf-8")
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            # Workspace creation always sets origin_verilog, a placeholder
            # that never exists for filelist inputs.
            origin_verilog=origin / "gcd.v",
            input_filelist=origin / "gcd.f",
        ),
    )

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.f")


def test_initial_rtl_globs_filelist_when_attributes_missing(tmp_path):
    # load_workspace restores neither input_filelist nor .sv sources, so the
    # checklist must rediscover the filelist ahead of any RTL sources.
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.f").write_text("gcd.sv\n", encoding="utf-8")
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.f")


def test_initial_rtl_globs_systemverilog_when_attributes_missing(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.sv")


def test_initial_rtl_accepts_plain_verilog(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.v").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin / "gcd.v"),
    )

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.v")


def test_initial_rtl_accepts_gzipped_verilog(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.v.gz").write_bytes(b"\x1f\x8bfake")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.v.gz")


def test_initial_rtl_reports_configured_file_missing(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            origin_verilog=origin / "gcd.v",
            input_filelist=origin / "gcd.f",
        ),
    )

    assert _rtl_item(workspace) == {
        "id": "provenance.initial.rtl",
        "step": "workspace",
        "category": "provenance",
        "owner": "checklist",
        "policy": "block",
        "state": "failed",
        "blocked": True,
        "title": "Initial RTL",
        "summary": "Required file is missing.",
        "source": {"kind": "provenance", "path": "origin/gcd.f"},
        "evidence": [{"kind": "provenance", "path": "origin/gcd.f"}],
    }


def test_home_checklist_flow_completed_tracks_final_harden_state(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            FlowStepEntry(
                name=step.value,
                tool="ecc",
                state=StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            )
            for step in (
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.LVS,
                StepEnum.FILLER,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.RCX,
                StepEnum.STA,
            )
        ]
        + [
            FlowStepEntry(
                name=StepEnum.HARDEN.value,
                tool="ecc",
                state=StateEnum.Ongoing.value,
                **step_fields(StepEnum.HARDEN.value, "ecc"),
            )
        ],
    }
    workspace.flow.data.get("steps", [])[-3]["tool"] = "kepler_formal"
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    refresh_step_checklist(workspace, step)
    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert home_items["flow.harden.completed"]["state"] == "failed"
    assert "Ongoing" in home_items["flow.harden.completed"]["summary"]

    workspace.flow.data.get("steps", [])[-1]["state"] = StateEnum.Success.value
    rebuild_home_checklist(workspace)
    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert home_items["flow.harden.completed"]["state"] == "pass"
    assert home_items["flow.harden.completed"]["blocked"] is False
    assert home_items["flow.harden.completed"]["summary"] == (
        "Required flow stage completed successfully."
    )


def test_home_checklist_prefers_step_gate_items_and_backfills_missing_snapshots(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.DRC.value, "ecc"),
            }
        ],
    }
    summary_path = tmp_path / "drc_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "analysis_revision": "quality-gates-v4",
                "gates": [
                    {
                        "id": "qor.drc.clean",
                        "title": "Final DRC clean",
                        "state": "failed",
                        "blocking": True,
                        "metrics": [
                            {"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}
                        ],
                        "evidence": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    step_checklist = tmp_path / "drc_ecc" / "checklist.json"
    step_checklist.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "status": "blocked",
                "requirements_status": "present",
                "checklist": [
                    {
                        "id": "quality.drc.clean",
                        "step": StepEnum.DRC.value,
                        "category": "quality_gate",
                        "owner": "qor",
                        "policy": "block",
                        "state": "failed",
                        "blocked": True,
                        "title": "Final DRC clean",
                        "summary": "drc_count=2",
                        "source": {"kind": "qor_gate", "path": "drc_ecc/analysis/qor_summary.json"},
                        "evidence": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with_snapshot = rebuild_home_checklist(workspace)
    assert sum(item["id"] == "quality.drc.clean" for item in with_snapshot["checklist"]) == 1

    step_checklist.unlink()
    backfilled = rebuild_home_checklist(workspace)
    assert sum(item["id"] == "quality.drc.clean" for item in backfilled["checklist"]) == 1


def test_home_checklist_uses_origin_golden_when_flow_has_no_synthesis(tmp_path):
    origin = tmp_path / "origin" / "gcd.v"
    origin.parent.mkdir()
    origin.write_text("module gcd; imported mapped netlist\nendmodule\n", encoding="utf-8")
    leftover = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v.gz"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("module gcd; leftover synthesis\nendmodule\n", encoding="utf-8")
    gate = tmp_path / "lvs_ecc" / "output" / "gcd_lvs.v.gz"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; lvs\nendmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FLOORPLAN,
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.LVS,
                StepEnum.FILLER,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    workspace.flow.data.get("steps", [])[5]["tool"] = "kepler_formal"
    workspace.flow.data.get("steps", [])[5]["input_step"] = "lvs"

    items = {item["id"]: item for item in _flow_items(workspace)}
    assert "flow.post_route_lec.completed" in items
    assert items["flow.post_route_lec.completed"]["state"] == "pass"


def test_home_checklist_ignores_leftover_synthesis_dir_without_synthesis_step(tmp_path):
    leftover = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v.gz"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("module gcd; leftover synthesis\nendmodule\n", encoding="utf-8")
    filler = tmp_path / "filler_ecc" / "output" / "gcd_filler.v.gz"
    filler.parent.mkdir(parents=True)
    filler.write_text("module gcd; filler\nendmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FLOORPLAN,
                StepEnum.FILLER,
                StepEnum.HARDEN,
            )
        ],
    }

    items = {item["id"]: item for item in _flow_items(workspace)}
    assert leftover.is_file()
    assert "flow.post_route_lec.completed" not in items


def test_home_checklist_uses_current_post_route_lec_result_not_stale_snapshot(tmp_path):
    origin = tmp_path / "origin" / "gcd.v"
    origin.parent.mkdir()
    origin.write_text("module gcd; imported mapped netlist\nendmodule\n", encoding="utf-8")
    gate = tmp_path / "filler_ecc" / "output" / "gcd_filler.v.gz"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; filler\nendmodule\n", encoding="utf-8")
    result_json = (
        tmp_path / "post_route_lec_kepler_formal" / "output" / "gcd_post_route_lec_result.json"
    )
    result_json.parent.mkdir(parents=True)
    origin_digest: Any = file_digest(origin)
    gate_digest: Any = file_digest(gate)
    result_json.write_text(
        json.dumps(
            {
                "status": "proven",
                "golden_verilog": str(origin),
                "gate_verilog": str(gate),
                "golden_sha256": origin_digest[0],
                "gate_sha256": gate_digest[0],
                "golden_size_bytes": origin_digest[1],
                "gate_size_bytes": gate_digest[1],
            }
        ),
        encoding="utf-8",
    )
    stale = tmp_path / "post_route_lec_kepler_formal" / "checklist.json"
    stale.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checklist": [
                    {
                        "id": "artifact.post_route_lec.result",
                        "step": "post_route_lec",
                        "category": "artifact",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "failed",
                        "blocked": True,
                        "title": "LEC result",
                        "summary": "LEC did not prove equivalence.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "home").mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FILLER,
                StepEnum.LVS,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.HARDEN,
            )
        ],
    }
    workspace.flow.data.get("steps", [])[2]["tool"] = "kepler_formal"
    workspace.flow.data.get("steps", [])[2]["directory"] = "post_route_lec_kepler_formal"

    home_items = {item["id"]: item for item in rebuild_home_checklist(workspace)["checklist"]}
    assert home_items["artifact.post_route_lec.result"]["state"] == "pass"
    assert home_items["artifact.post_route_lec.result"]["blocked"] is False


@pytest.mark.parametrize("saved_checklist", [True, False], ids=["saved pass", "no step checklist"])
def test_home_checklist_revalidates_an_inserted_lec_proof(tmp_path, saved_checklist):
    from types import SimpleNamespace

    from chipcompiler.tools.lec_result import write_step_result

    rtl = tmp_path / "origin" / "gcd.v"
    rtl.parent.mkdir()
    rtl.write_text("module gcd; endmodule\n", encoding="utf-8")
    fields = step_fields("lec@synthesis", "kepler_formal")
    step_dir = tmp_path / fields["directory"]
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; endmodule\n", encoding="utf-8")
    result_json = step_dir / "output" / "gcd_lec@synthesis_result.json"
    result_json.parent.mkdir(parents=True)
    write_step_result(
        SimpleNamespace(
            input=SimpleNamespace(golden_verilog=rtl, gate_verilog=gate),
            output=SimpleNamespace(json=result_json),
            report=SimpleNamespace(equiv_status=None, status=None),
        ),
        proven=True,
        golden_kind="rtl",
    )
    # The step checklist saved the pass when the proof was current (or is gone).
    (step_dir / ("checklist.json" if saved_checklist else "unrelated.json")).write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checklist": [
                    {
                        "id": "artifact.lec@synthesis.result",
                        "step": "lec@synthesis",
                        "category": "artifact",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "pass",
                        "blocked": False,
                        "title": "LEC result",
                        "summary": "LEC proved equivalence.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "home").mkdir()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", origin_verilog=rtl))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": tool,
                "state": StateEnum.Success.value,
                **step_fields(name, tool),
            }
            for name, tool in (("synthesis", "yosys"), ("lec@synthesis", "kepler_formal"))
        ],
    }

    rtl.write_text("module gcd; wire edited; endmodule\n", encoding="utf-8")

    home_items = {item["id"]: item for item in rebuild_home_checklist(workspace)["checklist"]}
    assert (
        home_items["artifact.lec@synthesis.result"]["state"],
        home_items["artifact.lec@synthesis.result"]["blocked"],
    ) == ("failed", True)


def test_rebuild_home_checklist_uses_canonical_workspace_path(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()

    data = rebuild_home_checklist(workspace)

    checklist_file = tmp_path / "home" / "checklist.json"
    assert checklist_file.is_file()
    persisted = json.loads(checklist_file.read_text(encoding="utf-8"))
    assert persisted["checklist"] == data["checklist"]

    Checklist(checklist_file).update(
        step="STA", type="Timing", item="check setup timing", state="pass"
    )
    healed = json.loads(checklist_file.read_text(encoding="utf-8"))
    assert [item["id"] for item in healed["checklist"] if item["step"] == "STA"] == [
        "sta.check.setup.timing"
    ]


def test_home_checklist_omits_post_route_lec_when_ledger_skips_it(tmp_path):
    """A ledger without post_route_lec produces no missing flow item for it."""
    from chipcompiler.data import SkippableStepEnum, StateEnum, StepEnum
    from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    ledger_without_post_route_lec: list[FlowStepEntry] = [
        FlowStepEntry(
            name=step.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(step.value, "ecc"),
        )
        for step in (StepEnum.ROUTING, StepEnum.DRC, StepEnum.LVS, StepEnum.FILLER)
    ] + [
        FlowStepEntry(
            name=StepEnum.RCX.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.RCX.value, "ecc"),
        ),
        FlowStepEntry(
            name=StepEnum.STA.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.STA.value, "ecc"),
        ),
        FlowStepEntry(
            name=StepEnum.HARDEN.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.HARDEN.value, "ecc"),
        ),
    ]
    assert all(
        step["name"] != SkippableStepEnum.POST_ROUTE_LEC.value
        for step in ledger_without_post_route_lec
    )
    workspace.flow.data = {"schema_version": 3, "steps": ledger_without_post_route_lec}

    rebuild_home_checklist(workspace)

    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert "flow.post_route_lec.completed" not in home_items
