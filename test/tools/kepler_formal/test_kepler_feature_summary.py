import json
import sys
from pathlib import Path

import pytest

from chipcompiler.data import KeplerFormalStep, OriginDesign, StateEnum, Workspace
from chipcompiler.engine.flow.workspace import FlowWorkspace
from chipcompiler.tools import eda
from chipcompiler.tools.kepler_formal import builder, runner

_COUNTS = """size of common inputs: 15994
size of diff0 inputs: 0
size of diff1 inputs: 1
size of common outputs: 45608
size of diff0 outputs: 2
size of diff1 outputs: 0
size of PIs in circuit 0: 15994
size of PIs in circuit 1: 15995
size of POs in circuit 0: 45610
size of POs in circuit 1: 45608
"""


@pytest.mark.parametrize(
    ("name", "sat", "verdict", "stdout", "state"),
    [
        ("post_route_lec", "UNSAT", "IDENTICAL", "No difference was found.", StateEnum.Success),
        ("lec@routing", "SAT", "NOT IDENTICAL", "Difference was found.", StateEnum.Imcomplete),
        ("lec@routing", "SAT", "DIFFERENT", "Difference was found.", StateEnum.Imcomplete),
    ],
)
def test_solver_feature_matches_result_and_survives_flow_completion(
    tmp_path, monkeypatch, name, sat, verdict, stdout, state
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top", top_module="top"))
    golden, gate = tmp_path / "golden.v", tmp_path / "gate.v"
    golden.write_text("module top(); endmodule\n")
    gate.write_text("module top(); endmodule // gate\n")
    step = builder.build_step(workspace, name, None, gate, golden)
    builder.build_step_space(step)
    assert step.directory and step.feature.step and step.output.json and step.report.status
    assert step.feature.step == step.directory / "feature" / f"{name}.step.json"
    line = f"[2026-12-12 11:32:10.606] [miter_logger] [info] Circuits are {verdict}"
    miter = f"{_COUNTS}[info] SAT solver finished: {sat}\n{line}\n"
    script = (
        f"from pathlib import Path\nPath('report/miter_log.txt').write_text({miter!r})\n"
        f"print({stdout!r})"
    )
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: ([sys.executable, "-c", script], {})
    )
    proven = state == StateEnum.Success
    assert runner.run_step(workspace, step) is proven
    feature = json.loads(step.feature.step.read_text())
    result = json.loads(step.output.json.read_text())
    assert feature["lec"] == {
        "status": "proven" if proven else "incomplete",
        "proven": proven,
        "verdict": f"Circuits are {verdict}",
        "sat_result": sat,
        "golden_kind": "netlist",
        "golden_verilog": str(golden),
        "gate_verilog": str(gate),
        "golden_sha256": result["golden_sha256"],
        "gate_sha256": result["gate_sha256"],
        "pi_count_golden": 15994,
        "pi_count_gate": 15995,
        "po_count_golden": 45610,
        "po_count_gate": 45608,
        "common_inputs": 15994,
        "diff0_inputs": 0,
        "diff1_inputs": 1,
        "common_outputs": 45608,
        "diff0_outputs": 2,
        "diff1_outputs": 0,
        "status_message": step.report.status.read_text().strip(),
        "equiv_status_lines": [line],
    }
    run = feature["run"]
    assert run["state"] == state.value and run["runtime_seconds"] > 0
    assert run["peak_memory_mb"] is None or run["peak_memory_mb"] > 0
    if proven:
        assert FlowWorkspace(workspace).save_step_flow_facts(step, state, 123, 456, {})
        assert json.loads(step.feature.step.read_text()) == {**feature, "constraints": {"sdc": {}}}


def test_missing_tool_replaces_previous_verdict_with_invalid_feature(tmp_path: Path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("CHIPCOMPILER_KEPLER_FORMAL_ROOT", raising=False)
    step = eda.create_step(workspace, "post_route_lec", "kepler_formal", None, None)
    assert isinstance(step, KeplerFormalStep)
    assert step.feature.step and step.report.miter_log and step.report.equiv_status
    step.report.miter_log.write_text("SAT solver finished: UNSAT\nCircuits are IDENTICAL\n")
    step.report.equiv_status.write_text("Circuits are IDENTICAL\n")
    assert not eda.run_step(workspace, step)
    feature = json.loads(step.feature.step.read_text())
    assert feature["run"] == {"state": "Invalid", "runtime_seconds": 0.0, "peak_memory_mb": None}
    lec = feature["lec"]
    assert (
        lec["status"],
        lec["proven"],
        lec["sat_result"],
        lec["verdict"],
        lec["equiv_status_lines"],
    ) == ("incomplete", False, None, None, [])
    assert "not available" in lec["status_message"]


def test_partial_solver_log_keeps_current_counts_without_claiming_a_proof(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top", top_module="top"))
    gate = tmp_path / "gate.v"
    gate.write_text("module top(); endmodule\n")
    step = builder.build_step(workspace, "post_route_lec", None, gate, gate)
    builder.build_step_space(step)
    assert step.feature.step
    script = (
        "from pathlib import Path\n"
        "Path('report/miter_log.txt').write_text("
        "'MiterStrategy::run starting\\nSAT solver finished: UNSAT\\nCircuits are IDENTICAL\\n'"
        "'MiterStrategy::run starting\\nsize of common inputs: 5\\nsize of POs in circuit 1: ')\n"
        "raise SystemExit(2)"
    )
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: ([sys.executable, "-c", script], {})
    )
    assert not runner.run_step(workspace, step)
    feature = json.loads(step.feature.step.read_text())
    lec = feature["lec"]
    assert feature["run"]["state"] == StateEnum.Imcomplete.value
    assert (lec["status"], lec["proven"], lec["sat_result"], lec["verdict"]) == (
        "incomplete",
        False,
        None,
        None,
    )
    assert (lec["common_inputs"], lec["po_count_gate"], lec["equiv_status_lines"]) == (5, None, [])
