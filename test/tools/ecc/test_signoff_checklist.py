import json

import pytest

from chipcompiler.data import (
    ChecklistState,
    EccAnalysis,
    EccOutput,
    EccStep,
    OriginDesign,
    Parameters,
    StateEnum,
    StepEnum,
    StepMetrics,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.tools.ecc.metrics import _quality_gates, build_qor_summary_payload
from chipcompiler.tools.ecc.signoff_checklist import (
    _step_artifact_items,
    refresh_step_checklist,
)
from test.flow_fixture import step_fields


def test_harden_mpc_area_gates_use_the_last_pre_route_success_db(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 105,
                    }
                }
            }
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.FLOORPLAN.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
            },
            {
                "name": StepEnum.ROUTING.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.ROUTING.value, "ecc"),
            },
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.DRC.value, "ecc"),
            },
        ],
    }
    route_db = tmp_path / "routing_ecc" / "feature" / "routing.db.json"
    route_db.parent.mkdir(parents=True)
    route_db.write_text(
        json.dumps({"Design Layout": {"die_area": 110}}),
        encoding="utf-8",
    )
    drc_db = tmp_path / "drc_ecc" / "feature" / "drc.db.json"
    drc_db.parent.mkdir(parents=True)
    drc_db.write_text(
        json.dumps({"Design Layout": {"die_area": 1}}),
        encoding="utf-8",
    )

    gates = {
        gate["id"]: gate
        for gate in _quality_gates(
            WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
            [],
            workspace,
        )
    }

    assert gates["qor.mpc.minimum_area"]["state"] == "pass"
    assert gates["qor.mpc.maximum_area"]["state"] == "failed"
    for gate in gates.values():
        assert gate["metrics"][0]["actual"] == 110
        assert gate["evidence"] == [
            {
                "kind": "feature",
                "path": "routing_ecc/feature/routing.db.json",
                "selector": "/Design Layout/die_area",
            }
        ]


def test_harden_mpc_area_gates_are_omitted_without_a_core_template(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"mpc": {}}),
    )

    assert (
        _quality_gates(
            WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
            [],
            workspace,
        )
        == []
    )


def test_harden_mpc_area_gates_are_unavailable_without_a_successful_physical_db(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 200,
                    }
                }
            }
        ),
    )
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

    gates = _quality_gates(
        WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
        [],
        workspace,
    )

    assert [gate["state"] for gate in gates] == ["unavailable", "unavailable"]


def test_harden_checklist_does_not_require_mpc_area_gates_without_mpc(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    summary_path = tmp_path / "harden_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps({"schema_version": 4, "gates": []}),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    refresh_step_checklist(workspace, step)

    assert not any(item["id"].startswith("quality.mpc.") for item in step.checklist.checklist)


def test_harden_qor_summary_persists_mpc_area_gate_results(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 105,
                    }
                }
            }
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.ROUTING.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.ROUTING.value, "ecc"),
            }
        ],
    }
    route_db = tmp_path / "routing_ecc" / "feature" / "routing.db.json"
    route_db.parent.mkdir(parents=True)
    route_db.write_text(
        json.dumps({"Design Layout": {"die_area": 110}}),
        encoding="utf-8",
    )

    summary = build_qor_summary_payload(
        workspace,
        WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
        StepMetrics(),
    )

    assert summary["quality_status"] == "blocked"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.mpc.minimum_area": "pass",
        "qor.mpc.maximum_area": "failed",
    }


def test_step_checklist_references_v4_qor_gate_without_recomputing_it(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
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
                StepEnum.FILLER,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    summary_path = tmp_path / "drc_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "gates": [
                    {
                        "id": "qor.drc.clean",
                        "title": "Final DRC clean",
                        "state": "failed",
                        "blocking": True,
                        "metrics": [
                            {"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}
                        ],
                        "evidence": [{"kind": "feature", "path": "feature/drc.step.json"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.DRC.value,
        directory=tmp_path / "drc_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "drc_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    item = step.checklist.checklist[0]
    assert item["id"] == "quality.drc.clean"
    assert item["owner"] == "qor"
    assert item["blocked"] is True
    assert item["source"] == {
        "kind": "qor_gate",
        "path": "drc_ecc/analysis/qor_summary.json",
        "gate_id": "qor.drc.clean",
    }


def test_harden_checklist_blocks_on_failed_mpc_area_gate_and_keeps_route_evidence(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(data={"mpc": {"core_template": {}}}),
    )
    (tmp_path / "home").mkdir()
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
                StepEnum.FILLER,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    summary_path = tmp_path / "harden_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "gates": [
                    {
                        "id": "qor.mpc.minimum_area",
                        "title": "MPC minimum die area",
                        "state": "pass",
                        "metrics": [
                            {
                                "id": "minimum_area",
                                "actual": 110,
                                "operator": ">=",
                                "expected": 100,
                            }
                        ],
                        "evidence": [
                            {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
                        ],
                    },
                    {
                        "id": "qor.mpc.maximum_area",
                        "title": "MPC maximum die area",
                        "state": "failed",
                        "metrics": [
                            {
                                "id": "maximum_area",
                                "actual": 110,
                                "operator": "<=",
                                "expected": 105,
                            }
                        ],
                        "evidence": [
                            {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    items = {item["id"]: item for item in step.checklist.checklist}
    assert items["quality.mpc.minimum_area"]["blocked"] is False
    assert items["quality.mpc.maximum_area"]["blocked"] is True
    assert items["quality.mpc.maximum_area"]["evidence"] == [
        {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
    ]


def test_macro_placement_checklist_blocks_until_manual_locations_are_ready(tmp_path):
    macro_location = tmp_path / "config" / "macro_location.tcl"
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(data={"macro": {"manual_placement": True}}),
        config={"macro_location": macro_location},
    )
    (tmp_path / "home").mkdir()
    step = EccStep(
        name=StepEnum.MACRO_PLACEMENT.value,
        directory=tmp_path / "macro_placement_ecc",
        checklist=ChecklistState(path=tmp_path / "macro_placement_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    item = step.checklist.checklist[0]
    assert item["id"] == "manual.macro.placement.required"
    assert item["blocked"] is True
    assert "Place macros in Chip Viewer" in item["summary"]

    workspace.parameters.data["macro"]["placements"] = [
        {"instance": "u_ram0", "x": 10.0, "y": 20.5, "orientation": "R0"}
    ]
    macro_location.parent.mkdir(parents=True, exist_ok=True)
    macro_location.write_text("placeInstance u_ram0 10 20.5 R0\n", encoding="utf-8")

    assert refresh_step_checklist(workspace, step) is True
    assert step.checklist.checklist[0]["state"] == "pass"


@pytest.mark.parametrize(
    "step_name",
    [
        StepEnum.PRE_FLOORPLAN.value,
        StepEnum.MACRO_PLACEMENT.value,
        StepEnum.PLACEMENT.value,
        StepEnum.CTS.value,
        StepEnum.ROUTING.value,
        StepEnum.FILLER.value,
        StepEnum.POST_FLOORPLAN.value,
    ],
)
def test_design_building_step_checks_the_design_it_hands_on(tmp_path, step_name):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    output_dir = tmp_path / step_name / "output"
    output_dir.mkdir(parents=True)
    step = EccStep(
        name=step_name,
        directory=tmp_path / step_name,
        output=EccOutput(
            dir=output_dir,
            def_=output_dir / f"gcd_{step_name}.def.gz",
            verilog=output_dir / f"gcd_{step_name}.v.gz",
            gds=output_dir / f"gcd_{step_name}.gds",
        ),
        checklist=ChecklistState(path=tmp_path / step_name / "checklist.json"),
    )

    # Nothing written yet, as after a failed or cancelled run.
    assert refresh_step_checklist(workspace, step) is False
    expected_ids = [
        (f"artifact.{step_name}.def", "failed"),
        (f"artifact.{step_name}.verilog", "failed"),
    ]
    if step_name == StepEnum.FILLER.value:
        # The filler step also owns antenna repair.
        expected_ids.append(("quality.antenna.repair", "warning"))
    assert [(item["id"], item["state"]) for item in step.checklist.checklist] == expected_ids

    assert step.output.def_ is not None and step.output.verilog is not None
    step.output.def_.write_bytes(b"DEF")
    step.output.verilog.write_bytes(b"module gcd; endmodule")

    # The declared GDS is not required: only filler writes one, and LVS checks it.
    assert refresh_step_checklist(workspace, step) is True
    expected_states = ["pass", "pass"]
    if step_name == StepEnum.FILLER.value:
        expected_states.append("warning")
    assert [item["state"] for item in step.checklist.checklist] == expected_states


@pytest.mark.parametrize(
    "step_name",
    [
        StepEnum.LVS.value,
        StepEnum.DRC.value,
        StepEnum.STA.value,
        StepEnum.DEFVIEW.value,
        "lec@cts",
    ],
)
def test_checker_and_utility_steps_get_no_design_output_items(tmp_path, step_name):
    from chipcompiler.tools.ecc.signoff_checklist import _builds_design

    assert _builds_design(step_name) is False


def test_macro_placement_checklist_has_no_gate_item_without_manual_placement(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _step_artifact_items(workspace, EccStep(name=StepEnum.MACRO_PLACEMENT.value)) == []


def test_routing_checklist_owns_setup_and_hold_repair(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = EccStep(name=StepEnum.ROUTING.value, tool="placeopt")

    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}

    owner = items["quality.routing.repair_owner"]
    assert owner["state"] == "pass"
    assert "PlaceOpt owns setup and hold repair during routing" in owner["summary"]
    hold = items["quality.routing.hold_repair"]
    assert hold["state"] == "warning"
    assert "MIN/FF" in hold["summary"]
    assert hold["policy"] == "warn"
    assert hold["blocked"] is False


def test_routing_hold_repair_passes_when_min_liberty_is_declared(tmp_path):
    sta_config = tmp_path / "sta_ecc.json"
    sta_config.write_text(json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}))
    workspace = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd"), config={"sta": sta_config}
    )
    step = EccStep(name=StepEnum.ROUTING.value, tool="placeopt")

    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}

    assert items["quality.routing.hold_repair"]["state"] == "pass"
