import gzip
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.tools.ecc_sizer import builder, runner
from chipcompiler.tools.ecc_sizer.extractor import RULES_FILE, load_sizer_local_rules
from chipcompiler.tools.ecc_sizer.measurements import SizerReports
from chipcompiler.tools.protocol import (
    active_attempt_id,
    active_managed_runner,
    child_termination_collector,
)

from ._sizer_helpers import _workspace


@pytest.mark.parametrize("retry", ["worse", "better", "invalid", "timeout", "signal"])
def test_managed_hold_invocations_have_distinct_results_and_logs(tmp_path, monkeypatch, retry):
    workspace = _workspace(tmp_path)
    step = builder.build_step(workspace, "timing_optimization", Path("in.def"), Path("in.v"))
    builder.build_step_space(step)
    work = builder.sizer_staging_def(step).parent
    work.mkdir(parents=True, exist_ok=True)
    reports = SizerReports(step, work)
    monkeypatch.setattr(runner, "get_sizer_command", lambda: ["sizer"])
    monkeypatch.setattr(runner, "build_post_dp_config", lambda *_: "drv")
    builder.sizer_pre_dp_staging_def(step).write_text("before")
    builder.sizer_pre_dp_staging_verilog(step).write_text("before")
    specs = []

    def invoke(spec):
        specs.append(spec)
        inv = spec.invocation_id
        # Like the terminal CAS publisher, never replace an existing result.
        with spec.tool_result_path.open("x") as result:
            result.write(inv)
        spec.log_dir.mkdir(parents=True)
        stdout = spec.log_dir / "stdout.log"
        stderr = spec.log_dir / "stderr.log"
        trial = inv == "hold_pre_dp"
        slack = 0 if trial and retry == "better" else -1
        stdout.write_text(
            f"{inv}\n=== OpenSTA Initial Timing Summary ===\n"
            f"max_slew_violations {int(inv == 'hold_initial')} worst_slew_slack 1\n"
            "max_cap_violations 0 worst_cap_slack 1\n"
            f"dual_corner_slack typ_setup_wns=1 ns min_hold_wns={slack} ns\n"
        )
        stderr.write_text(f"{inv}:stderr")
        for path in [builder.sizer_staging_def(step), builder.sizer_staging_verilog(step)]:
            path.write_bytes(gzip.compress(inv.encode()))
        return SimpleNamespace(
            attempt_id=spec.attempt_id,
            invocation_id=inv,
            raw_returncode=-11 if trial and retry == "signal" else 0,
            signal_number=None,
            timed_out=trial and retry == "timeout",
            termination_record={},
            tool_result_status="invalid" if trial and retry == "invalid" else "ok",
            stdout_log_path=stdout,
            stderr_log_path=stderr,
        )

    managed = Mock(invoke=invoke)
    with (
        active_attempt_id("attempt"),
        active_managed_runner(managed),
        child_termination_collector() as terms,
    ):
        if retry in {"timeout", "signal", "invalid"}:
            with pytest.raises(StepDiagnosticError):
                runner._run_hold_with_drv_recovery(workspace, step, reports, None)
        else:
            assert runner._run_hold_with_drv_recovery(workspace, step, reports, None)
    ids = [
        ("hold", "hold_initial"),
        ("drv", "drv_post_dp"),
        ("hold", "hold_after_drv"),
        ("hold", "hold_pre_dp"),
    ]
    assert [(s.pass_id, s.invocation_id) for s in specs] == ids
    assert [t["invocation_id"] for t in terms] == [inv for _, inv in ids]
    assert len({s.log_dir for s in specs}) == len(ids)
    assert step.log.file is not None and step.directory is not None
    log = step.log.file.read_text()
    for spec in specs:
        assert (
            spec.tool_result_path
            == step.directory
            / ".staging"
            / "attempt"
            / "tools"
            / spec.pass_id
            / spec.invocation_id
            / "tool-result.v1.json"
        )
        assert spec.tool_result_path.read_text() == spec.invocation_id
        assert spec.invocation_id + ":stderr" in log
    for path in [builder.sizer_staging_def(step), builder.sizer_staging_verilog(step)]:
        assert gzip.decompress(path.read_bytes()).decode() == (
            "hold_pre_dp" if retry == "better" else "hold_after_drv"
        )
    assert not list(work.glob("*.bak"))


def test_sizer_manifest_resolves_only_registered_codes():
    manifest = tomllib.loads(RULES_FILE.with_name("tool.toml").read_text())
    assert RULES_FILE.parent / manifest["local_rules_path"] == RULES_FILE
    catalog = json.loads((Path(__file__).parents[3] / "contracts/eda-errors.v1.json").read_text())
    rules = load_sizer_local_rules()
    assert rules
    assert {item["canonical_code"] for item in rules.values()} <= catalog["codes"].keys()
