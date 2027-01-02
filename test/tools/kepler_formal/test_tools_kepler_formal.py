#!/usr/bin/env python
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import (
    PDK,
    KeplerFormalStep,
    OriginDesign,
    OutputPaths,
    Parameters,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
    YosysOutput,
    YosysStep,
)
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.utility import json_write
from test.flow_fixture import step_fields
from test.tools.managed import completed

REPO_ROOT = Path(__file__).resolve().parents[3]
GCD_RTL = REPO_ROOT / "test" / "fixtures" / "gcd" / "gcd.v"


def _kepler_step(*args: Any, **kwargs: Any) -> Any:
    return KeplerFormalStep(*args, **kwargs)


def _yosys_step(*args: Any, **kwargs: Any) -> Any:
    return YosysStep(*args, **kwargs)


def _engine_flow(workspace: Any = None) -> Any:
    return EngineFlow(workspace=workspace)


def _workspace(tmp_path: Path) -> Workspace:
    lib = tmp_path / "stdcell.lib"
    lib.write_text("library(test) { }\n")
    return Workspace(
        directory=tmp_path / "ws",
        design=OriginDesign(
            name="gcd",
            top_module="gcd",
            origin_verilog=GCD_RTL,
        ),
        pdk=PDK(
            name="ics55",
            libs=[lib],
            tap_cell="TAPX1_9TSVT",
            fillers=["FILL4_9TSVT", "FILL8_9TSVT"],
        ),
        parameters=Parameters(data={"design": "gcd", "top_module": "gcd"}),
    )


def _write_netlist_pair(gate: Path, *, compressed: bool = False) -> tuple[Path, Path]:
    gate.parent.mkdir(parents=True, exist_ok=True)
    gcd_text = GCD_RTL.read_text()
    golden = gate.with_name("gcd_synthesis_golden.v")
    if compressed:
        gzip_gate = gate.with_name(f"{gate.stem}.v.gz")
        gzip_gate.write_bytes(gzip.compress(gcd_text.encode()))
        golden.write_text(gcd_text)
        return golden, gzip_gate
    gate.write_text(gcd_text)
    golden.write_text(gcd_text)
    return golden, gate


def test_kepler_formal_build_step_derives_golden_and_creates_workspace(tmp_path):
    from chipcompiler.tools.kepler_formal import builder

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"

    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
    )
    builder.build_step_space(step)

    assert step.tool == "kepler_formal"
    assert step.input.gate_verilog == gate
    assert step.input.golden_verilog == gate.with_name("gcd_synthesis_golden.v")
    assert step.data.config.name == "lec_config.yaml"
    assert step.output.json.name == "gcd_lec_result.json"
    assert step.directory.name == "lec_kepler_formal"
    assert step.report.dir.is_dir()
    assert step.data.dir.is_dir()


def test_kepler_formal_build_step_config_writes_yaml(tmp_path):
    from chipcompiler.tools.kepler_formal import builder

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)

    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    config = step.data.config.read_text()
    assert "verification: lec" in config
    assert "format: verilog" in config
    assert str(gate.with_name("gcd_synthesis_golden.v")) in config
    assert str(gate) in config
    assert str(workspace.pdk.libs[0]) in config
    assert str(step.report.miter_log) in config


@pytest.mark.parametrize(
    ("name", "filelist", "defines"),
    [
        # Synthesis reads a .v file or a plain-Verilog filelist with the native
        # read_verilog, which defines YOSYS too, anything else with read_slang.
        ("", None, "+define+SYNTHESIS\n+define+YOSYS\n"),
        ("design.f", f"{GCD_RTL}\n", "+define+SYNTHESIS\n+define+YOSYS\n"),
        ("design.f", f"+incdir+.\n{GCD_RTL}\n", "+define+SYNTHESIS\n"),
        # The filelist generated for several RTL entries has no suffix.
        ("filelist", f"+incdir+.\n{GCD_RTL}\n", "+define+SYNTHESIS\n"),
    ],
    ids=["rtl file", "plain filelist", "slang filelist", "suffixless filelist"],
)
def test_the_synthesis_lec_config_checks_the_rtl_against_the_netlist_with_sec(
    tmp_path, name, filelist, defines
):
    import yaml

    from chipcompiler.tools.kepler_formal import builder

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    rtl = GCD_RTL
    if filelist is not None:
        rtl = tmp_path / name
        rtl.write_text(filelist)
        workspace.design.input_filelist = rtl
    step: Any = builder.build_step(
        workspace=workspace,
        step_name="lec@synthesis",
        input_def=None,
        input_verilog=gate,
        input_db=rtl,
    )
    builder.build_step_space(step)

    builder.write_step_config(workspace, step)

    assert step.script.dir is not None
    rtl_filelist = step.script.dir / "rtl.f"
    assert yaml.safe_load(step.data.config.read_text()) == {
        "format": "sv2v",
        "verification": "sec",
        "input_paths": [[], [str(gate)]],
        "sv_design1_flist": str(rtl_filelist),
        "sv_design1_top": "gcd",
        "verilog_design2_top": "gcd",
        "liberty_files": [str(workspace.pdk.libs[0])],
        "log_file": str(step.report.miter_log),
    }
    # A filelist nests with -F so its entries resolve against its own directory.
    entry = f'"{rtl}"' if filelist is None else f'-F "{rtl}"'
    assert rtl_filelist.read_text() == f"{defines}{entry}\n"


@pytest.mark.parametrize(
    ("stdout", "returncode", "proven", "status"),
    [
        (
            "No binary-defined difference was found. SEC proved equivalence under the "
            "dual-rail steady-state abstraction at k = 9.\n",
            0,
            True,
            "completed with proven equivalence.",
        ),
        (
            "Difference was found. SEC found a counterexample at k = 2.\n",
            3,
            False,
            "did not prove equivalence: kepler-formal found a difference; "
            "see the miter log for details",
        ),
        # Conflicting verdicts fail: a difference outranks a proof marker.
        (
            "No difference was found.\nDifference was found. SEC found a counterexample.\n",
            0,
            False,
            "did not prove equivalence: kepler-formal found a difference; "
            "see the miter log for details",
        ),
    ],
)
def test_the_synthesis_lec_reads_the_sec_verdict(
    tmp_path, monkeypatch, stdout, returncode, proven, status
):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name="lec@synthesis",
        input_def=None,
        input_verilog=gate,
        input_db=GCD_RTL,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    def fake_run(self, spec):
        os.write(self.stdout_fd, stdout.encode())
        return completed(spec, returncode)

    monkeypatch.setattr(
        runner,
        "KeplerFormalSubFlow",
        lambda workspace, workspace_step: SimpleNamespace(update_step=lambda **_kw: None),
    )
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: (["kepler-formal"], {"PATH": "/tmp"})
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    assert runner.run_step(workspace=workspace, step=step) is proven
    # The RTL is read as is: no prepared compare copy of the golden.
    assert (
        step.report.status.read_text(),
        Path(step.data.dir, "golden_compare.v").exists(),
    ) == (f"kepler-formal SEC of the RTL and the netlist {status}\n", False)


@pytest.mark.parametrize("capture", ["", "/capture"])
def test_kepler_formal_runner_marks_success_from_proven_marker(tmp_path, monkeypatch, capture):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    golden, gate_gz = _write_netlist_pair(gate, compressed=True)

    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate_gz,
        input_db=golden,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", capture)
    monkeypatch.setenv("ECC_REPLAY_EXTERNAL", "ignored")
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")
    updates = []

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, info=None):
            updates.append((step_name, state))

    recorded = {}

    def fake_run(self, spec):
        assert self.merge_stderr and not spec.inherit_env
        recorded.update(cmd=list(spec.argv), env=spec.env)
        os.write(self.stdout_fd, b"kepler-formal run\nNo difference was found.\n")
        return completed(spec)

    monkeypatch.setattr(runner, "KeplerFormalSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        runner,
        "get_kepler_formal_runtime",
        lambda: (["kepler-formal"], {"PATH": "/tmp", "ECC_REPLAY_EXTERNAL": "inherited"}),
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    assert runner.run_step(workspace=workspace, step=step) is True
    assert ("run lec", StateEnum.Success) in updates
    assert ("analysis", StateEnum.Success) in updates
    payload = json.loads(step.output.json.read_text())
    assert payload["status"] == "proven"
    assert payload["gate_verilog"] == str(gate_gz)
    assert payload["golden_sha256"]
    assert payload["gate_sha256"]
    # The subprocess environment must not inherit sidecar loader overrides.
    assert "LD_LIBRARY_PATH" not in recorded["env"]
    assert "LD_PRELOAD" not in recorded["env"]
    assert "ECC_REPLAY_EXTERNAL" not in recorded["env"]
    assert recorded["env"].get("ECC_REPLAY_CAPTURE_DIR") == (capture or None)
    assert recorded["cmd"] == ["kepler-formal", "--config", str(step.data.config)]
    # The runner regenerates the YAML for the prepared compare netlists: the
    # gzipped gate is decompressed into a compare copy, while the plain,
    # filler-free golden passes through untouched.
    config_text = step.data.config.read_text()
    assert "gate_compare.v" in config_text
    assert str(step.input.golden_verilog) in config_text
    assert Path(step.data.dir, "gate_compare.v").is_file()
    assert _engine_flow(workspace=None).check_step_result(step) is True


def test_kepler_formal_runner_writes_incomplete_on_difference(tmp_path, monkeypatch):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, info=None):
            return None

    def fake_run(self, spec):
        os.write(self.stdout_fd, b"Difference was found. Please refer to the log for details.\n")
        return completed(spec)

    monkeypatch.setattr(runner, "KeplerFormalSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: (["kepler-formal"], {"PATH": "/tmp"})
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", fake_run)

    # kepler-formal exits 0 even for a definitive mismatch; only the stdout
    # evidence decides, so this must be a failed proof.
    assert runner.run_step(workspace=workspace, step=step) is False
    payload = json.loads(step.output.json.read_text())
    assert payload["status"] == "incomplete"
    assert "found a difference" in step.report.status.read_text()
    assert _engine_flow(workspace=None).check_step_result(step) is False


def test_kepler_formal_runner_writes_incomplete_on_error_or_missing_tool(tmp_path, monkeypatch):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    class FakeSubFlow:
        def __init__(self, workspace, workspace_step):
            pass

        def update_step(self, step_name, state, info=None):
            return None

    def raising_run(self, spec):
        raise OSError("kepler-formal exec format error")

    monkeypatch.setattr(runner, "KeplerFormalSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: (["kepler-formal"], {"PATH": "/tmp"})
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", raising_run)

    assert runner.run_step(workspace=workspace, step=step) is False
    payload = json.loads(step.output.json.read_text())
    assert payload["status"] == "incomplete"

    monkeypatch.setattr(runner, "get_kepler_formal_runtime", lambda: ([], {}))
    assert runner.run_step(workspace=workspace, step=step) is False
    assert "kepler-formal is not available" in Path(step.log.file).read_text()


def test_the_synthesis_lec_fails_when_the_files_its_rtl_reads_cannot_be_identified(
    tmp_path, monkeypatch
):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    rtl = tmp_path / "design.f"
    # -f resolves against the reading tool's working directory.
    rtl.write_text(f"-f {tmp_path / 'other.f'}\n")
    workspace.design.input_filelist = rtl
    step: Any = builder.build_step(
        workspace=workspace,
        step_name="lec@synthesis",
        input_def=None,
        input_verilog=gate,
        input_db=rtl,
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace=workspace, step=step)

    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("kepler-formal must not run")

    monkeypatch.setattr(
        runner,
        "KeplerFormalSubFlow",
        lambda workspace, workspace_step: SimpleNamespace(update_step=lambda **_kw: None),
    )
    monkeypatch.setattr(
        runner, "get_kepler_formal_runtime", lambda: (["kepler-formal"], {"PATH": "/tmp"})
    )
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", unexpected_run)

    assert runner.run_step(workspace=workspace, step=step) is False
    assert (
        json.loads(step.output.json.read_text())["status"],
        step.report.status.read_text(),
    ) == (
        "incomplete",
        "kepler-formal SEC of the RTL and the netlist did not prove equivalence: cannot "
        f"identify the files the RTL reads: {rtl}:1: unsupported filelist option '-f'\n",
    )


def test_prepare_compare_netlists_uses_liberty_supplies_and_lef_physical_classes(tmp_path):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = _workspace(tmp_path)
    lef = tmp_path / "io.lef"
    lef.write_text(
        "MACRO PCORNER\n  CLASS ENDCAP BOTTOMLEFT ;\nEND PCORNER\n"
        "MACRO PFILL10\n  CLASS PAD SPACER ;\nEND PFILL10\n"
    )
    workspace.pdk.lefs = [lef]
    workspace.pdk.libs[0].write_text(
        "library(test) {\n"
        "  cell (BUFX24_9TLVT) {\n"
        "    pg_pin (VDD) { pg_type : primary_power; }\n"
        "    pg_pin (VSS) { pg_type : primary_ground; }\n"
        "  }\n"
        "}\n"
    )
    netlist_text = (
        "module gcd(input a, output y);\n"
        "  BUFX24_9TLVT u0 (.A(a), .VDD(VDD), .VSS(VSS), .Y(y));\n"
        "  PCORNER corner ();\n"
        "  PFILL10 filler ();\n"
        "endmodule\n"
    )
    gate = tmp_path / "Synthesis_yosys" / "output" / "gcd_Synthesis.v"
    gate.parent.mkdir(parents=True)
    gate.write_text(netlist_text)
    golden = gate.with_name("gcd_Synthesis_golden.v")
    golden.write_text(netlist_text)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
        input_db=golden,
    )
    builder.build_step_space(step)

    prepared_golden, prepared_gate = runner._prepare_compare_netlists(workspace, step)

    expected = ["module gcd(input a, output y);", "  BUFX24_9TLVT u0 (.A(a), .Y(y));", "endmodule"]
    for prepared in (prepared_golden, prepared_gate):
        assert [line for line in prepared.read_text().splitlines() if line.strip()] == expected
    assert (golden.read_text(), gate.read_text()) == (netlist_text, netlist_text)


@pytest.mark.parametrize("filelist", [False, True], ids=["rtl file", "filelist"])
def test_engine_flow_wires_kepler_lec_and_skips_pre_step_advance(tmp_path, monkeypatch, filelist):
    import chipcompiler.tools as tools

    workspace = _workspace(tmp_path)
    if filelist:
        filelist_path = tmp_path / "design.f"
        filelist_path.write_text(f"{GCD_RTL}\n")
        workspace.design.input_filelist = filelist_path
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.SYNTHESIS.value,
                "tool": "yosys",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.SYNTHESIS.value, "yosys"),
            },
            {
                "name": "lec@synthesis",
                "tool": "kepler_formal",
                "state": StateEnum.Unstart.value,
                **step_fields("lec@synthesis", "kepler_formal"),
            },
            {
                "name": StepEnum.FLOORPLAN.value,
                "tool": "ecc",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
            },
        ],
    }
    assert workspace.flow.path is not None
    json_write(workspace.flow.path, workspace.flow.data)

    def fake_create_step(
        workspace,
        step,
        eda,
        input_def,
        input_verilog,
        input_db=None,
        **kwargs,
    ):
        if eda == "yosys":
            return _yosys_step(
                name=step,
                tool=eda,
                input=SimpleNamespace(def_=input_def, verilog=input_verilog, db=input_db),
                output=YosysOutput(
                    verilog=tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v.gz",
                    golden_verilog=(
                        tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis_golden.v"
                    ),
                    db=tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis_db",
                ),
            )
        if eda == "kepler_formal":
            return _kepler_step(
                name=step,
                tool=eda,
                input=SimpleNamespace(gate_verilog=input_verilog, golden_verilog=input_db),
                output=OutputPaths(
                    json=tmp_path / "lec_kepler_formal" / "output" / "gcd_lec_result.json"
                ),
            )
        return SimpleNamespace(
            name=step,
            tool=eda,
            input=SimpleNamespace(def_=input_def, verilog=input_verilog, db=input_db),
            output=SimpleNamespace(
                def_=tmp_path / "floorplan_ecc" / "output" / "gcd.def",
                verilog=tmp_path / "floorplan_ecc" / "output" / "gcd.v",
                db=tmp_path / "floorplan_ecc" / "output" / "gcd_db",
            ),
        )

    monkeypatch.setattr(tools, "create_step", fake_create_step)

    engine_flow = EngineFlow(workspace=workspace)
    engine_flow.create_step_workspaces()

    synth_step, lec_step, floorplan_step = engine_flow.workspace_steps
    # The synthesized netlist against the RTL Synthesis read: its filelist, else its file.
    assert (lec_step.input.gate_verilog, lec_step.input.golden_verilog) == (
        synth_step.output.verilog,
        workspace.design.input_filelist if filelist else GCD_RTL,
    )
    # The LEC step must not advance the physical input chain.
    assert floorplan_step.input.verilog == synth_step.output.verilog


def test_engine_flow_wires_kepler_post_route_lec_against_synthesis_gate(tmp_path, monkeypatch):
    import chipcompiler.tools as tools

    workspace = _workspace(tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.SYNTHESIS.value,
                "tool": "yosys",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.SYNTHESIS.value, "yosys"),
            },
            {
                "name": StepEnum.LVS.value,
                "tool": "ecc",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.LVS.value, "ecc"),
            },
            {
                "name": SkippableStepEnum.POST_ROUTE_LEC.value,
                "tool": "kepler_formal",
                "state": StateEnum.Unstart.value,
                **step_fields(SkippableStepEnum.POST_ROUTE_LEC.value, "kepler_formal"),
            },
        ],
    }
    assert workspace.flow.path is not None
    json_write(workspace.flow.path, workspace.flow.data)

    def fake_create_step(
        workspace,
        step,
        eda,
        input_def,
        input_verilog,
        input_db=None,
        **kwargs,
    ):
        if eda == "kepler_formal":
            return _kepler_step(
                name=step,
                tool=eda,
                input=SimpleNamespace(gate_verilog=input_verilog, golden_verilog=input_db),
                output=OutputPaths(json=tmp_path / step / "output" / f"gcd_{step}_result.json"),
            )
        if eda == "yosys":
            return _yosys_step(
                name=step,
                tool=eda,
                input=SimpleNamespace(def_=input_def, verilog=input_verilog, db=input_db),
                output=YosysOutput(
                    verilog=tmp_path / step / "output" / f"gcd_{step}.v.gz",
                    golden_verilog=tmp_path / step / "output" / f"gcd_{step}_golden.v",
                    db=tmp_path / step / "output" / f"gcd_{step}_db",
                ),
            )
        return SimpleNamespace(
            name=step,
            tool=eda,
            input=SimpleNamespace(def_=input_def, verilog=input_verilog, db=input_db),
            output=SimpleNamespace(
                def_=tmp_path / step / "output" / f"gcd_{step}.def.gz",
                verilog=tmp_path / step / "output" / f"gcd_{step}.v.gz",
                db=tmp_path / step / "output" / f"gcd_{step}_db",
            ),
        )

    monkeypatch.setattr(tools, "create_step", fake_create_step)

    engine_flow = EngineFlow(workspace=workspace)
    engine_flow.create_step_workspaces()

    synth_step, lvs_step, lec_step = engine_flow.workspace_steps
    assert lec_step.input.gate_verilog == lvs_step.output.verilog
    assert lec_step.input.golden_verilog == synth_step.output.verilog


def test_kepler_formal_config_yaml_contains_only_plain_values(tmp_path):
    import yaml

    from chipcompiler.tools.kepler_formal import builder

    workspace = _workspace(tmp_path)
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    _write_netlist_pair(gate)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
    )

    rendered = builder.build_lec_config_yaml(workspace, step)
    document = yaml.safe_load(rendered)

    for enum_name in (
        "StepEnum.",
        "SkippableStepEnum.",
        "StateEnum.",
        "LECEngineEnum.",
        "FlowStepCategory.",
    ):
        assert enum_name not in rendered
    assert document["verification"] == "lec"
    assert document["verilog_design2_top"] == "gcd"
    assert document["allow-boundary-mismatch"] is True
    assert all(isinstance(path, str) for pair in document["input_paths"] for path in pair)


def test_prepare_compare_netlists_flattens_hierarchical_golden_against_flat_gate(
    tmp_path, monkeypatch
):
    from chipcompiler.tools.kepler_formal import builder, netlist_prep, runner

    workspace = _workspace(tmp_path)
    golden = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    gate = tmp_path / "filler_ecc" / "output" / "gcd_filler.v"
    golden.parent.mkdir(parents=True, exist_ok=True)
    gate.parent.mkdir(parents=True, exist_ok=True)
    golden.write_text(
        "module sub_sync (input clk, input d, output q);\n"
        "  assign q = d;\n"
        "endmodule\n"
        "module gcd (input clk, input d, output q);\n"
        "  sub_sync u_sync (.clk(clk), .d(d), .q(q));\n"
        "endmodule\n",
        encoding="utf-8",
    )
    gate.write_text(
        "module gcd (input clk, input d, output q);\n"
        "  assign q = d;\n"
        "endmodule\n",
        encoding="utf-8",
    )
    assert netlist_prep.count_verilog_modules(golden) == 2
    assert netlist_prep.count_verilog_modules(gate) == 1

    step: Any = builder.build_step(
        workspace=workspace,
        step_name="post_route_lec",
        input_def=None,
        input_verilog=gate,
        input_db=golden,
    )
    builder.build_step_space(step)

    flattened_calls: list[tuple[Path, Path, str]] = []

    def fake_flatten(src: Path | str, dst: Path | str, top: str) -> Path:
        src_p, dst_p = Path(src), Path(dst)
        flattened_calls.append((src_p, dst_p, top))
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        dst_p.write_text(gate.read_text(encoding="utf-8"), encoding="utf-8")
        return dst_p

    monkeypatch.setattr(netlist_prep, "flatten_netlist_for_lec", fake_flatten)
    prepared_golden, prepared_gate = runner._prepare_compare_netlists(workspace, step)

    assert len(flattened_calls) == 1
    assert flattened_calls[0][2] == "gcd"
    assert prepared_golden == Path(step.data.dir) / "golden_compare.v"
    assert prepared_gate == gate
    assert netlist_prep.count_verilog_modules(prepared_golden) == 1


def test_yosys_synthesis_tcl_clears_keep_hierarchy_before_final_flatten():
    tcl = (
        Path(__file__).resolve().parents[3]
        / "chipcompiler"
        / "tools"
        / "yosys"
        / "scripts"
        / "yosys_synthesis.tcl"
    )
    text = tcl.read_text(encoding="utf-8")
    assert "setattr -unset keep_hierarchy *" in text
    assert "setattr -mod -unset keep_hierarchy *" in text
    assert "flatten -noscopeinfo -separator /" in text
