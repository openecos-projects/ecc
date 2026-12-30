import gzip
import json
from pathlib import Path

import pytest

from chipcompiler.data import EccStep, SkippableStepEnum, StateEnum, StepEnum, Workspace
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools.ecc_sizer import builder, runner
from chipcompiler.tools.ecc_sizer.measurements import (
    DualCornerSlack,
    OpenStaDrvSummary,
    parse_dual_corner_slack,
    parse_opensta_drv_summary,
)
from test.tools.managed import completed

from ._sizer_helpers import _patch_success_legalize, _subflow_states, _workspace, _write_staging


def _read_def(path: Path) -> str:
    return gzip.decompress(path.read_bytes()).decode()


def _slack(setup, hold) -> str:
    return f"dual_corner_slack typ_setup_wns={setup} ns min_hold_wns={hold} ns\n"


def test_parse_dual_corner_slack_within_pass(tmp_path):
    log = tmp_path / "step.log"
    assert parse_dual_corner_slack(log) is None
    log.write_text("Δ timing\n" + _slack("+0.12", "-5.2e-2"))
    assert parse_dual_corner_slack(log) == DualCornerSlack(0.12, -0.052)
    offset = log.stat().st_size
    assert parse_dual_corner_slack(log, start_offset=offset) is None
    with log.open("a") as stream:
        stream.write(_slack(0, 0.101) + "done\n")
    assert parse_dual_corner_slack(log) == DualCornerSlack(0, 0.101)
    assert parse_dual_corner_slack(str(log), start_offset=offset) == DualCornerSlack(0, 0.101)


@pytest.mark.parametrize(
    "line",
    [
        "no measurement\n",
        "dual_corner_slack typ_setup_wns=0.1 ns\n",
        _slack("invalid", 0),
        _slack(0, "1e"),
        _slack("nan", 0),
        _slack(0, "-inf"),
        _slack(1, 2) + _slack("inf", 0),
    ],
)
def test_parse_missing_or_invalid_dual_corner_slack(tmp_path, line):
    log = tmp_path / "step.log"
    log.write_text(line)
    assert parse_dual_corner_slack(log) is None


def _summary(section: str, slew: int, slack: float) -> str:
    return (
        f"=== OpenSTA {section} Timing Summary ===\n"
        "worst slack max 0.500\n"
        f"max_slew_violations {slew} worst_slew_slack {slack:+.3f}\n"
        "max_cap_violations 0 worst_cap_slack 1.2e-1\n"
    )


def test_parse_last_summary_within_pass(tmp_path):
    log = tmp_path / "step.log"
    log.write_text("Δ timing\n" + _summary("Initial", 4, -0.6) + _summary("Final", 0, 0.13))
    offset = log.stat().st_size
    with log.open("a") as stream:
        stream.write(_summary("Initial", 3, -0.44))
    assert parse_opensta_drv_summary(log) == OpenStaDrvSummary(0, 0.13, 0, 0.12)
    assert parse_opensta_drv_summary(log, start_offset=offset) is None
    assert parse_opensta_drv_summary(
        str(log), start_offset=offset, section="Initial"
    ) == OpenStaDrvSummary(3, -0.44, 0, 0.12)
    with log.open("a") as stream:
        stream.write(
            "=== OpenSTA Final Timing Summary ===\n"
            "max_slew_violations 1 worst_slew_slack -0.1\n"
            "max_cap_violations 2 worst_cap_slack -0.5\n"
        )
    assert parse_opensta_drv_summary(log) == OpenStaDrvSummary(1, -0.1, 2, -0.5)


def test_parse_missing_or_truncated_log(tmp_path):
    log = tmp_path / "step.log"
    assert parse_opensta_drv_summary(log) is None
    log.write_text(_summary("Final", 0, 0.13))
    assert parse_opensta_drv_summary(log, start_offset=log.stat().st_size + 1) is None
    assert parse_opensta_drv_summary(log, start_offset=-1) is None
    with log.open("a") as stream:
        stream.write("=== OpenSTA Final Timing Summary ===\n")
        stream.write("max_slew_violations 3 worst_slew_slack -0.440\n")
        stream.write(_summary("Initial", 0, 0.13))
    assert parse_opensta_drv_summary(log) is None


@pytest.mark.parametrize("slack", ["invalid", "nan", "1e", "inf"])
def test_parse_invalid_summary(tmp_path, slack):
    log = tmp_path / "step.log"
    log.write_text(_summary("Final", 0, 0.13).replace("+0.130", slack))
    assert parse_opensta_drv_summary(log) is None


_CLEAN = OpenStaDrvSummary(0, 0.130, 0, 0.12)
_TWO_SLEW = OpenStaDrvSummary(2, -0.440, 0, 0.12)
_THREE_SLEW = OpenStaDrvSummary(3, -0.440, 0, 0.12)
_ONE_CAP = OpenStaDrvSummary(0, 0.130, 1, -0.1)


@pytest.mark.parametrize(
    "before,after,expected",
    [
        (_CLEAN, _THREE_SLEW, True),
        (_CLEAN, _ONE_CAP, True),
        (_CLEAN, OpenStaDrvSummary(0, 0.037, 0, 0.12), True),
        (_CLEAN, OpenStaDrvSummary(0, 0.050, 0, 0.12), False),
        (OpenStaDrvSummary(0, 0.154, 0, 0.12), OpenStaDrvSummary(0, 0.078, 0, 0.12), False),
        (OpenStaDrvSummary(0, 0.040, 0, 0.12), OpenStaDrvSummary(0, 0.038, 0, 0.12), False),
        (OpenStaDrvSummary(0, 0.060, 0, 0.12), OpenStaDrvSummary(0, 0.030, 0, 0.12), False),
        (_TWO_SLEW, _TWO_SLEW, False),
        (_TWO_SLEW, _THREE_SLEW, True),
        (_ONE_CAP, _ONE_CAP, False),
        (None, None, False),
        (_CLEAN, None, False),
        (None, _CLEAN, False),
        (None, _THREE_SLEW, True),
        (None, _ONE_CAP, True),
    ],
)
def test_needs_post_dp_drv_repair(before, after, expected):
    assert runner._needs_post_dp_drv_repair(before, after) is expected


@pytest.fixture
def timing_step(tmp_path) -> tuple[Workspace, EccStep]:
    workspace = _workspace(tmp_path)
    sta_config = tmp_path / "sta_ecc.json"
    sta_config.write_text(json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}))
    workspace.config[StepEnum.STA.value] = sta_config
    step = builder.build_step(
        workspace, SkippableStepEnum.TIMING_OPT.value, Path("input.def"), Path("input.v")
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace, step)
    return workspace, step


def test_post_dp_config_reuses_setup_options(timing_step):
    workspace, step = timing_step
    cmd = builder.build_post_dp_config(workspace, step)
    assert cmd == step.script.dir / "post_dp.cmd_file"
    expected = (
        step.script.sizer_cmd.read_text()
        .replace("-def input.def", f"-def {builder.sizer_setup_staging_def(step)}")
        .replace("-v input.v", f"-v {builder.sizer_setup_staging_verilog(step)}")
    )
    assert cmd.read_text() == expected
    assert "-hold_only" not in expected
    builder.clear_hold_config(step)
    assert not cmd.exists()


def _write_slew(directory: Path, before: int, after: int) -> None:
    header = "Cell name, Pin name, rtran, ftran, rslk, fslk\n"
    pin = "Cell type: INV a/X pin direction: input max tran vio: 2 1\n"
    for phase, count in (("before", before), ("after", after)):
        (directory / f"{phase}_tran.csv").write_text(header + pin * count)


@pytest.fixture
def legalize(timing_step, monkeypatch):
    _, step = timing_step
    monkeypatch.setattr(runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(runner, "is_dreamplace_exist", lambda: True)
    return _patch_success_legalize(monkeypatch, runner, step)


@pytest.mark.parametrize(
    "hold_log", ["", _summary("Initial", 0, 0.078), _slack(0, 0), _slack(0, 0.1)]
)
def test_clean_or_missing_hold_summary_skips_recovery(timing_step, legalize, monkeypatch, hold_log):
    workspace, step = timing_step
    setup_log = _summary("Initial", 3, -0.44) + _summary("Final", 0, 0.154) + _slack(0, -0.1)
    logs = iter((setup_log, hold_log))

    def fake_run(self, spec):
        with step.log.file.open("a") as stream:
            stream.write(next(logs))
        _write_staging(step)
        return completed(spec)

    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    assert runner.run_step(workspace, step)
    assert list(logs) == []
    assert not builder.sizer_post_dp_cmd(step).exists()


@pytest.mark.parametrize("fail_pass", [None, 3, 4])
def test_post_dp_recovery(timing_step, legalize, monkeypatch, fail_pass):
    workspace, step = timing_step
    post_dp = builder.sizer_post_dp_cmd(step)
    post_dp.write_text("stale")
    output_def = builder.sizer_staging_def(step)
    output_v = builder.sizer_staging_verilog(step)
    setup_def = builder.sizer_setup_staging_def(step)
    setup_v = builder.sizer_setup_staging_verilog(step)
    calls = []

    def fake_run(self, spec):
        command, cwd = spec.argv, spec.cwd
        calls.append((Path(command[2]), Path(command[4])))
        number = len(calls)
        assert not output_def.exists() and not output_v.exists()
        if number > 1:
            source = 3 if number == 4 else 1
            assert (_read_def(setup_def), setup_v.read_text()) == (f"def {source}", f"v {source}")
        if number == 1:
            assert not post_dp.exists()
            _write_slew(Path(cwd), 5, 1)
            text = _summary("Final", 0, 0.130)
        elif number == 3:
            assert post_dp.is_file()
            _write_slew(Path(cwd), 3, 0)
            text = _summary("Final", 0, 0.140)
        else:
            text = _summary("Initial", 3, -0.440) + _summary("Final", 0, 0.130)
            text += f"[INFO RSZ-0032] Inserted {number} hold buffers.\n"
        with step.log.file.open("a") as stream:
            stream.write(text)
        if number != fail_pass:
            output_def.write_bytes(gzip.compress(f"def {number}".encode()))
            output_v.write_text(f"v {number}")
        return completed(spec)

    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    assert runner.run_step(workspace, step) is (fail_pass is None)
    hold = (step.script.sizer_hold_env, step.script.sizer_hold_cmd)
    expected = [
        (step.script.sizer_env, step.script.sizer_cmd),
        hold,
        (step.script.sizer_env, post_dp),
        hold,
    ]
    assert calls == expected[:fail_pass]
    assert legalize.tdp_seen == [(step, output_def, output_v, setup_def)]
    if fail_pass:
        assert _subflow_states(step)["run sizer"] == StateEnum.Imcomplete.value
        assert legalize.seen == []
        return
    assert legalize.seen == [(step, output_def, output_v, False)]
    assert (_read_def(output_def), output_v.read_text()) == ("def 4", "v 4")
    assert json.loads(step.feature.step.read_text())["sizer"] == {
        "scope": "optimizer_before_final_legalization",
        "before_slew_violating_pins": 5,
        "after_slew_violating_pins": 0,
        "hold_buffers_inserted": 4,
    }


@pytest.mark.parametrize("repair_drv", [False, True])
@pytest.mark.parametrize(
    "post_setup,pre_slack,pre_slew,returncode,keep_pre",
    [
        pytest.param(0.1, _slack(0, 0.101), 0, 0, True, id="closes-hold"),
        pytest.param(-0.1, _slack(-0.1, -0.01), 0, 0, True, id="improves-open-hold"),
        pytest.param(0.1, _slack(0.1, -0.052), 0, 0, False, id="unchanged"),
        pytest.param(0.1, _slack(0.1, -0.1), 0, 0, False, id="worse"),
        pytest.param(0, _slack(-0.001, 0.101), 0, 0, False, id="breaks-setup"),
        pytest.param(0.1, _slack(0.1, 0.101), 1, 0, False, id="breaks-drv"),
        pytest.param(0.1, "", 0, 0, False, id="missing-slack"),
        pytest.param(0.1, _slack(0.1, 0.101), 0, 1, False, id="failed"),
    ],
)
def test_pre_dp_hold_fallback(
    timing_step,
    legalize,
    monkeypatch,
    repair_drv,
    post_setup,
    pre_slack,
    pre_slew,
    returncode,
    keep_pre,
):
    workspace, step = timing_step
    output_def = builder.sizer_staging_def(step)
    output_v = builder.sizer_staging_verilog(step)
    setup_def = builder.sizer_setup_staging_def(step)
    setup_v = builder.sizer_setup_staging_verilog(step)
    pre_def = builder.sizer_pre_dp_staging_def(step)
    pre_v = builder.sizer_pre_dp_staging_verilog(step)
    for path in (pre_def, pre_v):
        path.write_text("stale")

    def refine(workspace, step, input_def, input_v, *, output_def):
        assert (_read_def(pre_def), pre_v.read_text()) == ("setup def", "setup v")
        output_def.write_bytes(gzip.compress(b"refined def"))
        return True

    hold = step.script.sizer_hold_cmd
    passes = [(step.script.sizer_cmd, "setup", _summary("Final", 0, 0.13))]
    if repair_drv:
        passes.extend(
            [
                (hold, "first", _summary("Initial", 1, -0.44) + _slack(0.1, 0.01)),
                (builder.sizer_post_dp_cmd(step), "repair", _summary("Final", 0, 0.13)),
            ]
        )
    passes.extend(
        [
            (
                hold,
                "post",
                _summary("Initial", 0, 0.13)
                + _slack(post_setup, -0.052)
                + "[INFO RSZ-0032] Inserted 2 hold buffers.\n",
            ),
            (
                hold,
                "pre",
                _summary("Initial", pre_slew, 0.13)
                + _summary("Final", 0, 0.13)
                + pre_slack
                + "[INFO RSZ-0032] Inserted 7 hold buffers.\n",
            ),
        ]
    )

    def fake_run(self, spec):
        command = spec.argv
        expected_cmd, stage, log = passes.pop(0)
        assert Path(command[4]) == expected_cmd
        assert not output_def.exists() and not output_v.exists()
        if stage == "setup":
            assert not pre_def.exists() and not pre_v.exists()
        elif stage == "pre":
            assert (_read_def(setup_def), setup_v.read_text()) == ("setup def", "setup v")
        elif stage == "post" and repair_drv:
            assert (_read_def(setup_def), setup_v.read_text()) == ("repair def", "repair v")
        else:
            assert (_read_def(setup_def), setup_v.read_text()) == ("refined def", "setup v")
        with step.log.file.open("a") as stream:
            stream.write(log)
        output_def.write_bytes(gzip.compress(f"{stage} def".encode()))
        output_v.write_text(f"{stage} v")
        return completed(spec, returncode if stage == "pre" else 0)

    monkeypatch.setattr(runner, "refine_layout_timing_dp", refine)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    assert runner.run_step(workspace, step)
    assert not passes
    assert legalize.seen == [(step, output_def, output_v, False)]
    selected = "pre" if keep_pre else "post"
    assert (_read_def(output_def), output_v.read_text()) == (f"{selected} def", f"{selected} v")
    assert not list(output_def.parent.glob("*.bak"))
    assert json.loads(step.feature.step.read_text())["sizer"] == {
        "scope": "optimizer_before_final_legalization",
        "hold_buffers_inserted": 7 if keep_pre else 2,
    }
