import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chipcompiler.data import SkippableStepEnum, StateEnum, StepEnum

from ._sizer_helpers import (
    ExplodingEccModule,
    _patch_success_legalize,
    _sizer_runtime,
    _subflow_states,
    _workspace,
    _write_staging,
)


def test_sizer_runner_invokes_generated_command_and_checks_outputs(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    calls = []

    def fake_run(command, cwd, stdout, stderr, check):
        calls.append((command, cwd, stdout, stderr, check))
        _write_staging(step)
        return SimpleNamespace(returncode=0)

    legalize_module = _patch_success_legalize(monkeypatch, sizer_runner, step)
    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert (
        sizer_runner.run_step(
            workspace,
            step,
            ecc_module=ExplodingEccModule(),
        )
        is True
    )
    states = _subflow_states(step)
    assert states["run sizer"] == StateEnum.Success.value
    assert states["run legalization"] == StateEnum.Success.value
    assert states["save data"] == StateEnum.Success.value
    assert Path(step.output.def_).read_text(encoding="utf-8") == "legal def\n"
    assert not Path(step.output.def_).read_text(encoding="utf-8").startswith("def\n")
    assert legalize_module.closed is True
    assert legalize_module.tdp_seen == []
    assert legalize_module.seen == [
        (
            step,
            sizer_builder.sizer_staging_def(step),
            sizer_builder.sizer_staging_verilog(step),
            False,
        )
    ]
    assert calls == [
        (
            [
                "/fake/sizer",
                "-env",
                str(step.script.sizer_env),
                "-f",
                str(step.script.sizer_cmd),
            ],
            str(step.data.steps[SkippableStepEnum.TIMING_OPT.value]),
            None,
            subprocess.STDOUT,
            False,
        )
    ]


def test_sizer_runner_stops_before_hold_pass_when_timing_dp_fails(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    sizer_cfg = tmp_path / "sizer_ecc.json"
    sizer_cfg.write_text(json.dumps({"post_setup_timing_dp": True}), encoding="utf-8")
    workspace.config["sizer"] = sizer_cfg
    min_lib = tmp_path / "ff_rcbest.lib"
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": [str(min_lib)]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    calls = []

    def fake_run(command, cwd, stdout, stderr, check):
        del cwd, stdout, stderr, check
        calls.append(command)
        _write_staging(step)
        return SimpleNamespace(returncode=0)

    legalize_module = _patch_success_legalize(monkeypatch, sizer_runner, step)
    monkeypatch.setattr(sizer_runner, "refine_layout_timing_dp", lambda *args, **kwargs: False)
    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sizer_runner.run_step(workspace, step) is False
    assert len(calls) == 1
    assert legalize_module.seen == []
    assert _subflow_states(step) == {
        "run sizer": StateEnum.Success.value,
        "run legalization": StateEnum.Imcomplete.value,
        "save data": StateEnum.Unstart.value,
    }
    assert not Path(step.output.def_).exists()


def test_sizer_runner_runs_ff_hold_pass_before_legalization(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    min_lib = tmp_path / "ff_rcbest.lib"
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": [str(min_lib)]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    calls = []

    def fake_run(command, cwd, stdout, stderr, check):
        del cwd, stdout, stderr, check
        calls.append(command)
        if len(calls) == 2:
            assert sizer_builder.sizer_setup_staging_def(step).is_file()
            assert sizer_builder.sizer_setup_staging_verilog(step).is_file()
        _write_staging(step)
        return type("Result", (), {"returncode": 0})()

    legalize_module = _patch_success_legalize(monkeypatch, sizer_runner, step)
    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sizer_runner.run_step(workspace, step) is True
    assert len(calls) == 2
    assert calls[0] == [
        "/fake/sizer",
        "-env",
        str(step.script.sizer_env),
        "-f",
        str(step.script.sizer_cmd),
    ]
    assert calls[1] == [
        "/fake/sizer",
        "-env",
        str(step.script.sizer_hold_env),
        "-f",
        str(step.script.sizer_hold_cmd),
    ]
    assert legalize_module.tdp_seen == []
    assert legalize_module.seen == [
        (
            step,
            sizer_builder.sizer_staging_def(step),
            sizer_builder.sizer_staging_verilog(step),
            False,
        )
    ]
    assert legalize_module.closed is True


def test_sizer_runner_opt_in_post_setup_timing_dp_runs_before_hold_pass(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    sizer_cfg = tmp_path / "sizer_ecc.json"
    sizer_cfg.write_text(json.dumps({"post_setup_timing_dp": True}), encoding="utf-8")
    workspace.config["sizer"] = sizer_cfg
    min_lib = tmp_path / "ff_rcbest.lib"
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": [str(min_lib)]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    calls = []

    def fake_run(command, cwd, stdout, stderr, check):
        del cwd, stdout, stderr, check
        calls.append(command)
        _write_staging(step)
        return SimpleNamespace(returncode=0)

    legalize_module = _patch_success_legalize(monkeypatch, sizer_runner, step)
    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sizer_runner.run_step(workspace, step) is True
    assert len(calls) == 2
    assert legalize_module.tdp_seen == [
        (
            step,
            sizer_builder.sizer_staging_def(step),
            sizer_builder.sizer_staging_verilog(step),
            sizer_builder.sizer_setup_staging_def(step),
        )
    ]
    assert legalize_module.seen == [
        (
            step,
            sizer_builder.sizer_staging_def(step),
            sizer_builder.sizer_staging_verilog(step),
            False,
        )
    ]
    assert legalize_module.closed is True


def test_sizer_runner_rejects_ff_hold_pass_without_new_outputs(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    calls = []

    def fake_run(command, cwd, stdout, stderr, check):
        del command, cwd, stdout, stderr, check
        calls.append(True)
        if len(calls) == 1:
            _write_staging(step)
        return SimpleNamespace(returncode=0)

    legalize_module = _patch_success_legalize(monkeypatch, sizer_runner, step)
    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sizer_runner.run_step(workspace, step) is False
    assert len(calls) == 2
    assert legalize_module.seen == []
    assert _subflow_states(step)["run sizer"] == StateEnum.Imcomplete.value


def test_sizer_runner_marks_subflow_invalid_when_tool_or_config_missing(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: False)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)

    assert sizer_runner.run_step(workspace, step) is False
    assert _subflow_states(step)["run sizer"] == StateEnum.Invalid.value

    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    assert step.script.sizer_cmd is not None
    os.remove(step.script.sizer_cmd)

    assert sizer_runner.run_step(workspace, step) is False
    assert _subflow_states(step)["run sizer"] == StateEnum.Invalid.value


def test_sizer_runner_does_not_run_sizer_when_dreamplace_is_missing(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    ran = []
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: ran.append((args, kwargs)) or SimpleNamespace(returncode=0),
    )

    assert sizer_runner.run_step(workspace, step) is False
    assert ran == []
    assert _subflow_states(step)["run legalization"] == StateEnum.Invalid.value
    assert not Path(step.output.def_).exists()


def test_sizer_runner_marks_subflow_incomplete_when_outputs_are_missing(
    tmp_path,
    monkeypatch,
):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, cwd, stdout, stderr, check: SimpleNamespace(returncode=0),
    )

    assert sizer_runner.run_step(workspace, step) is False
    assert _subflow_states(step)["run sizer"] == StateEnum.Imcomplete.value


def test_sizer_runner_marks_subflow_incomplete_when_tool_is_signal_terminated(
    tmp_path,
    monkeypatch,
    caplog,
):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)
    Path(step.log.file).write_text(
        "Read 527000 / 527400 Instances\n"
        "*** buffer overflow detected ***: terminated\n"
        "trailing line\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, cwd, stdout, stderr, check: SimpleNamespace(returncode=-6),
    )

    with caplog.at_level(logging.ERROR, logger=sizer_runner.__name__):
        assert sizer_runner.run_step(workspace, step) is False

    assert _subflow_states(step)["run sizer"] == StateEnum.Imcomplete.value
    assert not sizer_builder.sizer_staging_def(step).exists()
    assert not sizer_builder.sizer_staging_verilog(step).exists()
    failure = caplog.records[-1].getMessage()
    assert "signal=SIGABRT(6)" in failure
    assert "*** buffer overflow detected ***: terminated" in failure


def test_sizer_runner_reports_plain_exit_code_without_signal_or_fatal_line(
    tmp_path,
    monkeypatch,
    caplog,
):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, cwd, stdout, stderr, check: SimpleNamespace(returncode=1),
    )

    with caplog.at_level(logging.ERROR, logger=sizer_runner.__name__):
        assert sizer_runner.run_step(workspace, step) is False

    failure = caplog.records[-1].getMessage()
    assert "exit_code=1" in failure
    assert "signal=" not in failure
    assert "fatal_log_line=''" in failure


def test_sizer_runner_inherits_captured_stdio_instead_of_truncating_step_log(
    tmp_path,
    monkeypatch,
):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import runner as sizer_runner

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)
    Path(step.log.file).write_text("preface\n", encoding="utf-8")
    seen = {}

    def fake_run(command, cwd, stdout, stderr, check):
        del command, cwd, check
        seen["stdout"] = stdout
        seen["stderr"] = stderr
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(sizer_runner, "get_sizer_command", lambda: ["/fake/sizer"])
    monkeypatch.setattr(sizer_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(sizer_runner, "is_dreamplace_exist", lambda: True)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sizer_runner.run_step(workspace, step) is False
    assert seen["stdout"] is None
    assert seen["stderr"] is subprocess.STDOUT
    assert Path(step.log.file).read_text(encoding="utf-8") == "preface\n"


def test_public_sizer_run_marks_invalid_when_tool_missing(tmp_path, monkeypatch):
    from chipcompiler.tools import run_step as public_run_step
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)

    assert public_run_step(workspace, step) is False
    assert _subflow_states(step)["run sizer"] == StateEnum.Invalid.value


def test_public_sizer_run_marks_invalid_when_runtime_missing(tmp_path, monkeypatch):
    from chipcompiler.tools import run_step as public_run_step
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.delenv("CHIPCOMPILER_ECC_SIZER_ROOT", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sizer = bin_dir / "Sizer"
    sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    sizer.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)

    assert public_run_step(workspace, step) is False
    assert _subflow_states(step)["run sizer"] == StateEnum.Invalid.value
    with open(str(step.script.sizer_env), encoding="utf-8") as file:
        assert "-tclFile" not in file.read()
