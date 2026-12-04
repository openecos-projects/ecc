"""Persisted flow.json topology matches ledger steps across creation, edits, and derivation."""

import json
from copy import deepcopy
from pathlib import Path

from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.ledger import save_ledger
from chipcompiler.data.flow.topology import (
    FLOW_TOPOLOGY_SCHEMA_VERSION,
    build_flow_topology,
    stamp_flow_topology,
)
from chipcompiler.data.workspace import Flow
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.reconcile import reconcile_workspace
from chipcompiler.engine.workspace.derive import derive_workspace


def test_filler_rcx_sta_power_topology_captures_dependencies_and_parallel_stage():
    ledger = build_dynamic_flow_data(
        {"start_step": "filler", "end_step": "power_analysis", "skip_steps": []}
    )
    topology = build_flow_topology(ledger.get("steps", []))

    assert topology == {
        "schema_version": FLOW_TOPOLOGY_SCHEMA_VERSION,
        "steps": {
            "filler": {
                "stage": 1,
                "design_source": None,
                "needs": {"routed": None},
            },
            "lvs": {
                "stage": 2,
                "design_source": "filler",
                "needs": {"filled": "filler"},
            },
            "drc": {
                "stage": 2,
                "design_source": "filler",
                "needs": {"filled": "filler"},
            },
            "antenna_check": {
                "stage": 2,
                "design_source": "filler",
                "needs": {"filled": "filler"},
            },
            "post_route_lec": {
                "stage": 2,
                "design_source": "filler",
                "needs": {"filled": "filler", "golden_netlist": None},
            },
            "rcx": {
                "stage": 2,
                "design_source": "filler",
                "needs": {"filled": "filler"},
            },
            "sta": {
                "stage": 3,
                "design_source": "filler",
                "needs": {"clock_tree": None, "filled": "filler", "parasitics": "rcx"},
            },
            "power_analysis": {
                "stage": 3,
                "design_source": "filler",
                "needs": {"clock_tree": None, "filled": "filler", "parasitics": "rcx"},
            },
        },
    }


def test_explicit_input_step_updates_design_source_and_parallel_wave():
    ledger = build_dynamic_flow_data(
        {
            "start_step": "filler",
            "end_step": "sta",
            "skip_steps": ["antenna_check", "post_route_lec"],
        }
    )
    steps = ledger.get("steps", [])
    by_name = {step["name"]: step for step in steps}
    by_name["drc"]["input_step"] = "lvs"
    by_name["sta"]["input_step"] = "drc"

    topology = build_flow_topology(steps)

    assert topology["steps"]["filler"]["stage"] == 1
    assert topology["steps"]["lvs"]["stage"] == 2
    assert topology["steps"]["drc"]["stage"] == 3
    assert topology["steps"]["drc"]["design_source"] == "lvs"
    assert topology["steps"]["rcx"]["stage"] == 3
    assert topology["steps"]["rcx"]["design_source"] == "filler"
    assert topology["steps"]["sta"]["stage"] == 4
    assert topology["steps"]["sta"]["design_source"] == "drc"
    assert topology["steps"]["sta"]["needs"]["parasitics"] == "rcx"


def test_inserted_lec_topology_checks_anchor_without_breaking_pnr_chain():
    ledger = build_dynamic_flow_data(
        {"start_step": "synthesis", "end_step": "pre_floorplan", "insert_steps": ["lec@synthesis"]}
    )
    topology = build_flow_topology(ledger.get("steps", []))

    assert topology == {
        "schema_version": FLOW_TOPOLOGY_SCHEMA_VERSION,
        "steps": {
            "synthesis": {
                "stage": 1,
                "design_source": None,
                "needs": {"rtl": None},
            },
            "lec@synthesis": {
                "stage": 2,
                "design_source": "synthesis",
                "needs": {"golden_netlist": "synthesis", "netlist": "synthesis"},
            },
            "pre_floorplan": {
                "stage": 3,
                "design_source": "synthesis",
                "needs": {"netlist": "synthesis"},
            },
        },
    }


def test_skipped_step_does_not_supply_design_source_or_needs():
    ledger = build_dynamic_flow_data(
        {
            "start_step": "filler",
            "end_step": "sta",
            "skip_steps": ["lvs", "drc", "antenna_check", "post_route_lec"],
        }
    )
    steps = ledger.get("steps", [])
    steps[1]["state"] = "Skipped"  # rcx

    topology = build_flow_topology(steps)

    assert topology["steps"]["sta"] == {
        "stage": 3,
        "design_source": "filler",
        "needs": {"clock_tree": None, "filled": "filler", "parasitics": None},
    }


def test_save_ledger_persists_topology_and_rolls_back_on_write_failure(tmp_path, monkeypatch):
    flow_path = tmp_path / "home" / "flow.json"
    flow_path.parent.mkdir(parents=True)
    initial = build_dynamic_flow_data({"start_step": "filler", "end_step": "rcx", "skip_steps": []})
    flow = Flow(path=flow_path, data=initial)

    assert save_ledger(flow) is True
    on_disk = json.loads(flow_path.read_text(encoding="utf-8"))
    expected = build_flow_topology(initial.get("steps", []))
    assert on_disk["topology"] == expected
    assert flow.data.get("topology") == expected

    # Mutate steps and fail json_write: memory must restore the previous topology.
    extended = build_dynamic_flow_data(
        {"start_step": "filler", "end_step": "sta", "skip_steps": []}
    )
    flow.data["steps"] = extended.get("steps", [])
    monkeypatch.setattr("chipcompiler.utility.json_write", lambda _path, _data: False)

    assert save_ledger(flow) is False
    assert flow.data.get("topology") == expected


def test_stamp_flow_topology_drops_stale_topology_for_invalid_or_duplicate_steps():
    valid = build_dynamic_flow_data({"start_step": "routing", "end_step": "filler"})
    stamp_flow_topology(valid)
    assert "topology" in valid

    duplicate = deepcopy(valid)
    dup_steps = duplicate.get("steps", [])
    dup_steps.append(deepcopy(dup_steps[0]))
    stamp_flow_topology(duplicate)
    assert "topology" not in duplicate

    dangling_input = deepcopy(valid)
    dangling_input.get("steps", [])[0]["input_step"] = "nonexistent"
    stamp_flow_topology(dangling_input)
    assert "topology" not in dangling_input


def test_workspace_creation_reconcile_extension_and_derivation_keep_topology_in_sync(
    tmp_path, minimal_ics55_pdk_factory
):
    fixture = Path(__file__).parents[1] / "fixtures" / "workspace_spec" / "valid.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    spec = deepcopy(payload["workspaceSpec"])
    bindings = deepcopy(payload["workspaceBindings"])
    bindings["inputs"] = {
        key: str(fixture.parent / value) for key, value in bindings["inputs"].items()
    }
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))

    source = tmp_path / "source"
    create_workspace_from_spec(source, spec, bindings)
    created_ledger = json.loads((source / "home" / "flow.json").read_text(encoding="utf-8"))
    assert created_ledger["topology"] == build_flow_topology(created_ledger["steps"])
    assert (
        created_ledger["topology"]["steps"]["sta"]["stage"]
        == created_ledger["topology"]["steps"]["power_analysis"]["stage"]
    )
    assert created_ledger["topology"]["steps"]["sta"]["design_source"] == "filler"
    assert created_ledger["topology"]["steps"]["sta"]["needs"]["parasitics"] == "rcx"

    # Shortening the range during derivation recomputes topology to match the trimmed list.
    derived_dir = tmp_path / "derived"
    derive_workspace(source, derived_dir, through_step="pre_floorplan")
    derived_ledger = json.loads((derived_dir / "home" / "flow.json").read_text(encoding="utf-8"))
    assert list(derived_ledger["topology"]["steps"]) == ["synthesis", "pre_floorplan"]
    assert derived_ledger["topology"] == build_flow_topology(derived_ledger["steps"])
    assert derived_ledger["topology"]["steps"]["synthesis"]["design_source"] is None

    # Extending the range via reconcile updates flow.json topology without a separate save_ledger.
    reconcile_result = reconcile_workspace(
        derived_dir,
        {"start": "synthesis", "end": "macro_placement", "skip_steps": ["diff_opt"]},
    )
    assert reconcile_result.outcome == "extended"
    extended_ledger = json.loads((derived_dir / "home" / "flow.json").read_text(encoding="utf-8"))
    assert list(extended_ledger["topology"]["steps"]) == [
        "synthesis",
        "pre_floorplan",
        "macro_placement",
    ]
    assert extended_ledger["topology"] == build_flow_topology(extended_ledger["steps"])
