#!/usr/bin/env python
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.data import (
    LogPaths,
    ScriptPaths,
    StateEnum,
    StepInput,
    YosysData,
    YosysFeature,
    YosysOutput,
    YosysReport,
)
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools.yosys import runner
from test.tools.managed import completed


def _build_workspace_and_step(
    tmp_path: Path, sdc: dict | None = None
) -> tuple[Any, Any, Path, Path, Path]:
    script_dir = tmp_path / "script"
    script_dir.mkdir()

    rtl_file = tmp_path / "top.v"
    rtl_file.write_text("module top; endmodule\n")

    output_file = tmp_path / "output.v"
    golden_file = tmp_path / "output_golden.v"
    log_file = tmp_path / "yosys.log"

    workspace = SimpleNamespace(
        design=SimpleNamespace(input_filelist="", name="top", top_module="top"),
        pdk=SimpleNamespace(sdc=None),
        parameters=SimpleNamespace(data={"sdc": sdc or {}}),
    )
    step = SimpleNamespace(
        input=StepInput(verilog=rtl_file),
        feature=YosysFeature(),
        report=YosysReport(),
        output=YosysOutput(verilog=output_file, golden_verilog=golden_file),
        log=LogPaths(file=log_file),
        script=ScriptPaths(dir=script_dir),
        directory=tmp_path,
    )
    return workspace, step, output_file, golden_file, log_file


def test_run_step_uses_local_env_and_runs_synthesis(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.delenv("ECC_REPLAY_START_NS", raising=False)
    workspace, step, output_file, golden_file, _ = _build_workspace_and_step(tmp_path)
    runtime_env = {"PATH": "/opt/yosys/bin", "CUSTOM_ENV": "1", "TMPDIR": "/tmp"}
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "capture"))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")
    updates = []
    run_calls = []
    check_calls = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_check_slang_support(yosys_cmd, cwd_dir, yosys_env, log_file):
        check_calls.append(
            {
                "yosys_cmd": list(yosys_cmd),
                "cwd": cwd_dir,
                "env": yosys_env.copy(),
            }
        )
        return True

    def fake_run(self, spec):
        assert self.merge_stderr and not spec.inherit_env
        run_calls.append(spec)
        if spec.argv == ("yosys", "yosys_synthesis.tcl"):
            output_file.write_text("module top(); endmodule\n")
            golden_file.write_text("module top(); endmodule\n")
            return completed(spec)
        raise AssertionError(f"Unexpected command: {spec.argv}")

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], runtime_env))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", fake_check_slang_support)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    sta_calls = []
    monkeypatch.setattr(
        runner,
        "_run_ecc_synthesis_sta",
        lambda **kwargs: (
            sta_calls.append((kwargs, os.environ.get("ECC_REPLAY_CAPTURE_DIR"))) or True
        ),
    )

    result = runner.run_step(workspace=workspace, step=step)

    assert result is True
    assert len(check_calls) == 1
    assert check_calls[0]["yosys_cmd"] == ["yosys"]
    assert check_calls[0]["cwd"] == str(step.script.dir)
    assert check_calls[0]["env"] == runtime_env
    assert len(run_calls) == 1
    assert run_calls[0].argv == ("yosys", "yosys_synthesis.tcl")
    assert run_calls[0].cwd == step.script.dir
    offset = run_calls[0].env["ECC_REPLAY_OFFSET_NS"]
    assert int(offset) > 0
    assert run_calls[0].env == {**runtime_env, "ECC_REPLAY_OFFSET_NS": offset}
    assert sta_calls == [({"workspace": workspace, "step": step, "ecc_module": None}, None)]
    assert ("run yosys", StateEnum.Success) in updates
    assert ("analysis", StateEnum.Success) in updates


@pytest.mark.skipif(os.name != "posix", reason="short ABC scratch paths are POSIX-specific")
def test_run_step_shortens_inherited_tmpdir_for_yosys(tmp_path, monkeypatch):
    workspace, step, *_ = _build_workspace_and_step(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / ("a" * 48)))
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], os.environ.copy()))
    monkeypatch.setattr(runner, "YosysSubFlow", Mock())
    calls = []

    def fake_run(self, spec):
        cmd, env = spec.argv, spec.env
        short_dir = env["TMPDIR"]
        assert short_dir == env["TMP"] == env["TEMP"]
        assert short_dir.startswith("/tmp/ey-") and len(short_dir) <= 32
        assert Path(short_dir).is_dir()
        calls.append((cmd[-1], short_dir))
        if cmd[-1] == "yosys_synthesis.tcl":
            raise OSError("synthesis launch failed")
        report = completed(spec)
        report.stdout_log_path.write_bytes(b"Yosys 0.70+16")
        return report

    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    assert runner.run_step(workspace, step) is False
    short_dir = calls[0][1]
    assert calls == [(arg, short_dir) for arg in ("-V", "help read_slang", "yosys_synthesis.tcl")]
    assert not Path(short_dir).exists()


def test_run_step_keeps_synthesis_success_when_sta_report_fails(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, _ = _build_workspace_and_step(tmp_path)
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        output_file.write_text("module top(); endmodule\n")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", lambda **kwargs: False)

    assert runner.run_step(workspace=workspace, step=step) is True
    assert ("run yosys", StateEnum.Success) in updates
    assert ("analysis", StateEnum.Success) in updates


def test_run_step_fails_when_a_clock_target_is_not_a_top_module_port(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, log_file = _build_workspace_and_step(
        tmp_path,
        sdc={"primary_clocks": "create_clock -name CLK_clk -period 10 [get_ports clock_x]"},
    )
    updates = []
    after_synthesis = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        output_file.write_text("module top(clk, a, y);\n  input clk;\nendmodule\n")
        golden_file.write_text("module top(clk, a, y);\nendmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(
        runner, "_run_ecc_synthesis_sta", lambda **kwargs: after_synthesis.append("sta")
    )
    monkeypatch.setattr(
        runner, "build_step_metrics", lambda **kwargs: after_synthesis.append("metrics")
    )

    assert runner.run_step(workspace=workspace, step=step) is False
    assert updates == [("run yosys", StateEnum.Invalid)]
    assert after_synthesis == []
    assert log_file.read_text().splitlines()[-1] == (
        "ERROR: clock target 'clock_x' of the timing constraints is not a port of "
        "top module 'top'; closest ports: clk"
    )


def test_run_step_marks_invalid_when_slang_check_fails(tmp_path, monkeypatch):
    workspace, step, _, _, log_file = _build_workspace_and_step(tmp_path)
    updates = []
    run_calls = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_check_slang_support(yosys_cmd, cwd_dir, yosys_env, log_file):
        log_file.write("Error: yosys slang frontend check failed.\n")
        return False

    def fake_run(self, spec):
        run_calls.append(spec)
        raise AssertionError("Synthesis should not run when slang check fails")

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", fake_check_slang_support)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    result = runner.run_step(workspace=workspace, step=step)

    assert result is False
    assert run_calls == []
    assert ("run yosys", StateEnum.Invalid) in updates
    assert "slang frontend check failed" in log_file.read_text()


def test_run_step_skips_slang_check_for_native_verilog(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, _ = _build_workspace_and_step(tmp_path)
    step.data = YosysData(requires_slang=False)
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fail_slang_check(*args, **kwargs):
        raise AssertionError("native Verilog must not probe the Slang frontend")

    def fake_run(self, spec):
        output_file.write_text("module top(); endmodule\n")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", fail_slang_check)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", lambda **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    assert runner.run_step(workspace=workspace, step=step) is True
    assert ("run yosys", StateEnum.Success) in updates


def test_run_step_marks_invalid_when_yosys_is_missing(tmp_path, monkeypatch):
    workspace, step, _, _, log_file = _build_workspace_and_step(tmp_path)
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: ([], {"PATH": "/tmp"}))

    result = runner.run_step(workspace=workspace, step=step)

    assert result is False
    assert ("run yosys", StateEnum.Invalid) in updates
    assert "yosys is not available" in log_file.read_text()


def test_run_step_records_missing_step_directory_as_incomplete(tmp_path, monkeypatch):
    from chipcompiler.data import (
        LogPaths,
        OriginDesign,
        ScriptPaths,
        StepInput,
        Workspace,
        YosysOutput,
        YosysStep,
    )

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    rtl = tmp_path / "top.v"
    rtl.write_text("module top; endmodule\n", encoding="utf-8")
    step = YosysStep(
        name="synthesis",
        tool="yosys",
        directory=None,
        input=StepInput(verilog=rtl),
        output=YosysOutput(verilog=tmp_path / "output.v"),
        log=LogPaths(file=tmp_path / "yosys.log"),
        script=ScriptPaths(dir=None),
    )
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, *, step_name, state):
            updates.append((step_name, state))

    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {}))
    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)

    assert runner.run_step(workspace=workspace, step=step) is False
    assert updates[-1] == ("run yosys", StateEnum.Imcomplete)


def test_run_step_marks_invalid_when_yosys_version_check_fails(tmp_path, monkeypatch):
    workspace, step, _, _, log_file = _build_workspace_and_step(tmp_path)
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fail_run(*args, **kwargs):
        raise AssertionError("Synthesis must not run when Yosys version is unsupported")

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(
        runner,
        "check_yosys_version",
        lambda *args, **kwargs: (False, "0.66+1", "Yosys 0.66+1 is older than required >= 0.67."),
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fail_run)

    result = runner.run_step(workspace=workspace, step=step)

    assert result is False
    assert ("run yosys", StateEnum.Invalid) in updates
    assert "older than required >= 0.67" in log_file.read_text()


def test_run_step_skips_synthesis_sta_when_flow_no_clock_is_enabled(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, _log_file = _build_workspace_and_step(tmp_path)
    step.name = "synthesis"
    workspace.parameters.data = {
        "_flow": {"no_clock": True},
        "clock": "",
        "frequency_max": 0,
        "sdc": {},
    }
    updates = []
    sta_calls = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        output_file.write_text("module top(); endmodule\n")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", lambda **kwargs: sta_calls.append(kwargs))

    assert runner.run_step(workspace=workspace, step=step) is True
    assert sta_calls == []
    assert ("run yosys", StateEnum.Success) in updates
    assert ("analysis", StateEnum.Success) in updates


def test_run_step_skips_synthesis_sta_when_run_analysis_is_disabled(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, _log_file = _build_workspace_and_step(tmp_path)
    step.name = "synthesis"
    workspace.parameters.data = {
        "run_analysis": False,
        "sdc": {},
    }
    updates = []
    sta_calls = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        output_file.write_text("module top(); endmodule\n")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", lambda **kwargs: sta_calls.append(kwargs))

    assert runner.run_step(workspace=workspace, step=step) is True
    assert sta_calls == []
    assert ("run yosys", StateEnum.Success) in updates
    assert ("analysis", StateEnum.Success) in updates


def test_run_step_rejects_empty_gzip_output_netlist(tmp_path, monkeypatch):
    import gzip

    workspace, step, _output_file, golden_file, log_file = _build_workspace_and_step(tmp_path)
    gz_output = tmp_path / "output.v.gz"
    step.output.verilog = gz_output
    updates = []
    after_synthesis = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        with gzip.open(gz_output, "wt", encoding="utf-8") as fh:
            fh.write("")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(
        runner, "_run_ecc_synthesis_sta", lambda **kwargs: after_synthesis.append("sta")
    )
    monkeypatch.setattr(
        runner, "build_step_metrics", lambda **kwargs: after_synthesis.append("metrics")
    )

    assert runner.run_step(workspace=workspace, step=step) is False
    assert updates == [("run yosys", StateEnum.Invalid)]
    assert after_synthesis == []
    assert "is empty" in log_file.read_text()


def test_run_step_rejects_netlist_missing_top_module(tmp_path, monkeypatch):
    workspace, step, output_file, golden_file, log_file = _build_workspace_and_step(tmp_path)
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        output_file.write_text("module other(); endmodule\n")
        golden_file.write_text("module top(); endmodule\n")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    assert runner.run_step(workspace=workspace, step=step) is False
    assert updates == [("run yosys", StateEnum.Invalid)]
    assert "does not define top module 'top'" in log_file.read_text()


def test_run_step_stream_compresses_staged_plain_netlists_to_gzip(tmp_path, monkeypatch):
    import gzip

    workspace, step, _output_file, golden_file, _log_file = _build_workspace_and_step(tmp_path)
    gz_output = tmp_path / "output.v.gz"
    gz_sim = tmp_path / "output_sim.v.gz"
    step.output.verilog = gz_output
    step.output.sim_verilog = gz_sim
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, runtime="", memory=0, info=None):
            updates.append((step_name, state))

    def fake_run(self, spec):
        Path(f"{gz_output}.tmp").write_text("module top(); endmodule\n", encoding="utf-8")
        Path(f"{gz_sim}.tmp").write_text("module top(); endmodule\n", encoding="utf-8")
        golden_file.write_text("module top(); endmodule\n", encoding="utf-8")
        return completed(spec)

    monkeypatch.setattr(runner, "YosysSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "YosysChecklist", Mock())
    monkeypatch.setattr(runner, "build_step_metrics", lambda workspace, step: None)
    monkeypatch.setattr(runner, "get_yosys_runtime", lambda: (["yosys"], {"PATH": "/tmp"}))
    monkeypatch.setattr(runner, "check_yosys_version", lambda *_a, **_k: (True, "0.70+16", ""))
    monkeypatch.setattr(runner, "check_slang_support", lambda *args, **kwargs: True)
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", lambda **kwargs: True)

    assert runner.run_step(workspace=workspace, step=step) is True
    assert ("run yosys", StateEnum.Success) in updates
    assert not Path(f"{gz_output}.tmp").exists()
    assert not Path(f"{gz_sim}.tmp").exists()
    with gzip.open(gz_output, "rt", encoding="utf-8") as fh:
        assert fh.read() == "module top(); endmodule\n"
    with gzip.open(gz_sim, "rt", encoding="utf-8") as fh:
        assert fh.read() == "module top(); endmodule\n"


def test_yosys_synthesis_tcl_always_skips_intermediate_fine_abc():
    script = (Path(runner.__file__).resolve().parent / "scripts" / "yosys_synthesis.tcl").read_text(
        encoding="utf-8"
    )
    assert "synth -noabc -run fine:" in script
    assert "\nsynth -run fine:" not in script
    assert "  synth -run fine:" not in script
    assert "\ntechmap -map +/techmap.v\n" not in script
    assert "\nshare\n" not in script


@pytest.mark.parametrize(
    ("text", "top", "expected"),
    [
        (
            "module top; wire \\foo.endmodule ; wire \\a//b ; endmodule\n",
            "top",
            (True, True, True, False, None),
        ),
        ("module\ntop;\nwire foo$endmodule;\nendmodule\n", "top", (True, True, True, False, None)),
        ("module \\top ; endmodule\n", "top", (True, True, True, False, None)),
        (
            'module top; localparam s = "ok\\\r\nline"; endmodule\n',
            "top",
            (True, True, True, False, None),
        ),
        (
            "module top; endmodule module trailing;\n",
            "top",
            (True, True, True, True, "truncated module missing endmodule"),
        ),
        (
            "module top; /* unterminated",
            "top",
            (True, True, False, True, "unterminated block comment"),
        ),
        (
            'module top; localparam s = "bad\n"; endmodule',
            "top",
            (True, True, False, True, "unterminated string literal"),
        ),
        ("  // comment only\n/* block */\n", "top", (False, False, False, False, None)),
    ],
)
def test_scan_verilog_netlist_handles_lexical_edge_cases(text, top, expected):
    import io

    assert runner._scan_verilog_netlist(io.StringIO(text), top=top) == expected


def test_run_ecc_synthesis_sta_disables_sdf_by_default_and_gates_power(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc import runner as ecc_runner

    workspace, step, *_ = _build_workspace_and_step(tmp_path)
    workspace.logger = Mock()
    calls = []
    monkeypatch.setattr(
        ecc_runner,
        "run_sta_without_spef",
        lambda **kwargs: calls.append(kwargs) or True,
    )
    for key in ("ECC_SYNTH_OUTPUT_SDF", "ECC_SKIP_SYNTH_POWER", "ECC_GEOMETRY_MODE"):
        monkeypatch.delenv(key, raising=False)

    assert runner._run_ecc_synthesis_sta(workspace, step) is True
    assert calls[-1]["output_sdf"] is False
    assert calls[-1]["estimate_power"] is True

    monkeypatch.setenv("ECC_GEOMETRY_MODE", "headless")
    assert runner._run_ecc_synthesis_sta(workspace, step) is True
    assert calls[-1]["estimate_power"] is False

    monkeypatch.setenv("ECC_SKIP_SYNTH_POWER", "0")
    monkeypatch.setenv("ECC_SYNTH_OUTPUT_SDF", "1")
    assert runner._run_ecc_synthesis_sta(workspace, step) is True
    assert calls[-1]["output_sdf"] is True
    assert calls[-1]["estimate_power"] is True


def test_process_managed_tool_runner_mirrors_live_output_and_refuses_symlink(tmp_path):
    import sys

    from chipcompiler.runtime.protocol.invocation import InvocationSpec
    from chipcompiler.runtime.supervisor.managed import ToolInvocationError

    mirror = tmp_path / "log" / "synthesis.log"
    spec = InvocationSpec(
        argv=(
            sys.executable,
            "-c",
            "import sys; print('yosys_out'); print('yosys_err', file=sys.stderr)",
        ),
        cwd=tmp_path,
        step_id="synthesis",
        step_kind="synthesis",
        capability="synthesis.rtl@1",
        tool_id="yosys",
        tool_version="0.70+16",
        attempt_id="att_mirror",
        invocation_id="yosys_main",
    )
    report = ProcessManagedToolRunner(merge_stderr=True, mirror_log_path=mirror).invoke(spec)
    assert report.raw_returncode == 0
    assert "yosys_out" in mirror.read_text(encoding="utf-8")
    assert "yosys_err" in mirror.read_text(encoding="utf-8")
    assert "yosys_out" in report.stdout_log_path.read_text(encoding="utf-8")

    target = tmp_path / "protected.txt"
    target.write_text("safe\n", encoding="utf-8")
    sym = tmp_path / "log" / "symlink.log"
    sym.symlink_to(target)
    with pytest.raises(ToolInvocationError):
        ProcessManagedToolRunner(merge_stderr=True, mirror_log_path=sym).invoke(spec)
    assert target.read_text(encoding="utf-8") == "safe\n"
