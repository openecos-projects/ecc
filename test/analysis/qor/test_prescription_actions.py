"""Regression coverage for explanations and runnable QoR actions."""

import shlex
from dataclasses import replace
from types import SimpleNamespace

import pytest

from chipcompiler.analysis.qor.diagnosis import build_diagnoses
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.prescriptions import build_prescriptions, format_cli_command
from chipcompiler.analysis.qor.trajectory import evaluate_pre_route_early_warning
from test.analysis.qor.helpers import gcd_metrics, make_inputs, make_metric


def test_routed_density_is_not_a_prune_or_an_io_repair():
    metrics = gcd_metrics()
    key = "effective_std_cell_utilization"
    metrics[key] = make_metric(key, 0.97)
    metrics["sta_setup_wns"].value = -0.25
    inputs = make_inputs(
        metrics,
        tclk_ns=10.0,
        critical_path_anatomy=SimpleNamespace(bottleneck_class="io_constrained"),
    )
    bundle = compute_features(inputs)
    assert evaluate_pre_route_early_warning(inputs, bundle).severity == "NONE"
    args = evaluate_feasibility(inputs), evaluate_dimensions(bundle, inputs), bundle, inputs
    proposals = {item.root_cause_code: item for item in build_prescriptions(*args)}
    assert "physical.congestion_cliff" not in proposals
    assert all(item.param_patch for item in proposals.values())
    diagnosis = next(
        d for d in build_diagnoses(*args) if d.root_cause_code == "setup.io_constraints"
    )
    assert not diagnosis.interventions[0].param_patch
    assert "I/O" in diagnosis.validation_required


def test_command_forks_then_applies_before_resuming():
    value = "x $HOME; echo 'literal'"
    command = format_cli_command("placement", {"key": value, "flag": False})
    fork, apply, run = map(shlex.split, command.split(" && "))
    assert fork[:3] == ["ecc", "workspace", "fork"]
    assert fork[-2:] == ["--from", "placement"]
    assert apply[:3] == ["ecc", "param", "apply"]
    assert apply[-4:] == ["--set", "key=" + value, "--set", "flag=false"]
    assert run == ["ecc", "run", "--project", "$PROJECT", "--workspace", "$CANDIDATE", "--resume"]
    assert format_cli_command(None, {}) == ""
    assert format_cli_command("placement", {}) == ""


def test_drv_priority_follows_gate_policy():
    metrics = gcd_metrics()
    metrics["sta_setup_wns"].value = -0.25
    metrics["sta_max_transition_violation_count"].value = 1
    inputs = make_inputs(metrics, tclk_ns=10.0)
    bundle = compute_features(inputs)
    feasibility = evaluate_feasibility(inputs)
    dimensions = evaluate_dimensions(bundle, inputs)
    for blocking, tier in ((False, 5), (True, 3)):
        gates = [
            replace(g, blocks_tapeout=blocking) if g.id == "GATE_MAX_TRANSITION" else g
            for g in feasibility.gates
        ]
        args = replace(feasibility, gates=gates), dimensions, bundle, inputs
        for items in (build_prescriptions(*args), build_diagnoses(*args)):
            priorities = {x.root_cause_code: x.priority_tier for x in items}
            assert priorities["tdrc.slew_cap_violation"] == tier
            assert any(
                code and code.startswith("setup.") and p == 4 for code, p in priorities.items()
            )


def _proposals(inputs):
    bundle = compute_features(inputs)
    return build_prescriptions(
        evaluate_feasibility(inputs), evaluate_dimensions(bundle, inputs), bundle, inputs
    )


@pytest.mark.parametrize("profile", ["timing_critical", "low_power"])
def test_low_power_relaxes_only_tight_fanout_and_drops_applied_strategy(profile):
    metrics = gcd_metrics()
    metrics["sta_setup_wns"].value = 1.62
    for fanout in (None, 12, 16, 32):
        inputs = make_inputs(
            metrics,
            tclk_ns=10,
            lvt_active=True,
            profile=profile,
            current_cts_max_fanout=fanout,
            current_params={"synthesis.strategy": "AREA 2"},
        )
        assert [p.param_patch for p in _proposals(inputs)] == (
            [{"cts.max_fanout": 16}] if fanout == 12 else []
        )


def test_congestion_priority_and_fixed_die(tmp_path):
    from chipcompiler.analysis.qor.context import extract_knobs_and_vt

    metrics = gcd_metrics()
    metrics["sta_setup_wns"].value = -1
    metrics["drc_count"].value = 20
    metrics["effective_std_cell_utilization"] = make_metric("effective_std_cell_utilization", 0.9)
    inputs = make_inputs(metrics, tclk_ns=10, current_core_util_param=0.5)
    inputs.flow_states["pre_floorplan"] = "Success"
    inputs.fixed_outline = False
    # Density and a DRC count alone cannot establish routed overflow.
    assert all(not p.param_patch for p in _proposals(inputs))
    metrics["route_la_total_overflow"] = make_metric("route_la_total_overflow", 3, step="routing")
    inputs.verified_congestion_counts = True
    (proposal,) = [p for p in _proposals(inputs) if p.param_patch]
    assert proposal.root_cause_code == "physical.congestion_cliff"
    assert proposal.param_patch == {"floorplan.core_util": 0.45}
    assert not proposal.escalation

    params = {
        "core": {"utilitization": 0.5},
        "step_params": {"placement": {"place.routability_opt_flag": 1}},
        "config_overrides": {
            "floorplan": {
                "die_builder": {
                    "mode": "die_size",
                    "die_size": {"width_micron": 820, "height_micron": 820},
                }
            }
        },
    }
    inputs.current_params, _ = extract_knobs_and_vt(tmp_path, params)
    assert inputs.current_params["floorplan.die_builder.die_size.width_micron"] == 820
    assert inputs.current_params["placement:place.routability_opt_flag"] == 1
    proposals = _proposals(inputs)
    assert all(not p.param_patch and not p.cli_command for p in proposals)
    proposal = next(p for p in proposals if p.root_cause_code == "physical.congestion_cliff")
    assert any("macro.placements" in line for line in proposal.guardrails)
    assert "core_util" not in proposal.cli_command

    bundle = compute_features(inputs)
    diagnoses = build_diagnoses(
        evaluate_feasibility(inputs), evaluate_dimensions(bundle, inputs), bundle, inputs
    )
    assert diagnoses
    for diagnosis in diagnoses:
        for item in diagnosis.interventions:
            assert not item.param_patch
            assert item.rerun_from_step != "pre_floorplan"
