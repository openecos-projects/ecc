"""Regression coverage for explanations and runnable QoR actions."""

import shlex
from dataclasses import replace
from types import SimpleNamespace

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
    io = proposals["setup.io_constraints"]
    assert io.rerun_from_step is None and not io.param_patch and not io.cli_command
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
