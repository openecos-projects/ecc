"""Stage A bleed-stop regression tests (FI-16, FI-18, FI-23, FI-24)."""

from types import SimpleNamespace

from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.diagnostics.pressure import classify_kill_oom
from chipcompiler.tools.yosys import runner as yosys_runner


def test_yosys_nonzero_exit_rejected_even_if_netlist_exists(tmp_path, monkeypatch):
    """FI-16: Yosys writes a syntactically plausible netlist then exits non-zero -> MUST return
    False.
    """
    rtl_in = tmp_path / "top.v"
    rtl_in.write_text("module top(input clk); endmodule\n", encoding="utf-8")
    verilog_out = tmp_path / "out.v"
    verilog_out.write_text("module top(input clk); endmodule\n", encoding="utf-8")
    log_path = tmp_path / "yosys.log"
    subflow_states: list[tuple[str, object]] = []

    class FakeSubFlow:
        def __init__(self, **_kwargs):
            pass

        def update_step(self, step_name, state):
            subflow_states.append((step_name, state))

    monkeypatch.setattr(yosys_runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(yosys_runner, "get_yosys_runtime", lambda: (["yosys"], {}))
    monkeypatch.setattr(yosys_runner, "check_yosys_version", lambda **_kw: (True, "0.40", ""))
    monkeypatch.setattr(yosys_runner, "check_slang_support", lambda **_kw: True)
    monkeypatch.setattr(
        yosys_runner.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1),
    )

    step = SimpleNamespace(
        name="synthesis",
        directory=str(tmp_path),
        log=SimpleNamespace(file=str(log_path)),
        input=SimpleNamespace(verilog=str(rtl_in)),
        script=SimpleNamespace(dir=str(tmp_path)),
        output=SimpleNamespace(verilog=str(verilog_out), sim_verilog=None, golden_verilog=None),
        data=SimpleNamespace(dir=str(tmp_path), requires_slang=False),
    )
    workspace = SimpleNamespace(
        parameters=SimpleNamespace(data={}),
        design=SimpleNamespace(top="top", input_filelist=""),
    )

    ok = yosys_runner.run_step(workspace, step)  # type: ignore[arg-type]
    assert ok is False
    assert subflow_states and subflow_states[-1][0] == "run yosys"


def test_pressure_three_boolean_oom_attribution():
    """FI-23/FI-24: OOM confirmation requires exclusive domain or verified victim identity."""
    # Exclusive container/cgroup OOM -> confirmed
    code, conf, facts = classify_kill_oom(
        {
            "oom_kill_delta": 1,
            "process_tree_isolated": True,
            "resource_domain_exclusive": True,
            "victim_identity_verified": False,
            "evidence_complete": True,
        }
    )
    assert (code, conf) == ("resource.oom_killed", "confirmed")
    assert facts["resource_domain_exclusive"] is True

    # Shared cgroup with positive delta and unverified victim -> MUST NOT false-confirm OOM
    code2, conf2, _ = classify_kill_oom(
        {
            "oom_kill_delta": 1,
            "process_tree_isolated": True,
            "resource_domain_exclusive": False,
            "victim_identity_verified": False,
            "evidence_complete": True,
        }
    )
    assert (code2, conf2) == ("step.killed", "unknown")


def test_crash_never_overwritten_by_input_error_log_rule(tmp_path):
    """FI-18: Confirmed native tool crash must never be downgraded to input_error."""
    log = tmp_path / "sizer.log"
    log.write_text(
        "ERROR: Cannot open file: foo.tcl\n*** buffer overflow detected ***: terminated\n",
        encoding="utf-8",
    )
    failure = step_failure(
        FailureKind.TOOL_CRASH,
        "sizer failed: signal=SIGSEGV(11)",
        log_file=log,
        workspace_dir=tmp_path,
        step_name="timing_optimization",
    )
    assert failure["kind"] == FailureKind.TOOL_CRASH.value
