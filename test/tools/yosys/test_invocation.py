"""Exercise the managed process boundary with a stand-in Yosys executable."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from chipcompiler.data.workspace.models import OriginDesign, Workspace
from chipcompiler.tools.yosys import invocation
from chipcompiler.tools.yosys.area import runner


@pytest.mark.parametrize(
    ("maximum_bits", "answer", "status"),
    [(64, "map", "complete"), (63, "stop", "unmapped_memory")],
)
def test_area_handshake_obeys_memory_admission(tmp_path, monkeypatch, maximum_bits, answer, status):
    work = tmp_path
    workspace = Workspace(directory=work, design=OriginDesign(top_module="top"))
    step = SimpleNamespace(feature=SimpleNamespace(stat=work / "stat.json"))
    monkeypatch.setattr(runner.builder, "build_step", lambda *_a, **_kw: step)
    monkeypatch.setattr(runner.builder, "build_step_space", lambda _step: None)
    monkeypatch.setattr(runner.builder, "stage_scripts", lambda _step: work)
    monkeypatch.setattr(runner.builder, "generate_global_var_tcl", lambda *_a, **_kw: "")
    memory = {
        "type": "$mem",
        "parameters": {"WIDTH": 8, "SIZE": 8, "RD_PORTS": 1, "WR_PORTS": 1},
    }
    top = {"attributes": {"top": "1"}, "ports": {}, "cells": {"ram": memory}}
    (work / "coarse.json").write_text(json.dumps({"modules": {"top": top}}))
    script = work / "yosys.py"
    script.write_text(
        """
import os, sys, signal
from pathlib import Path
signal.alarm(10)
Path("yosys.log").write_text("Yosys 0.70+16\\n")
os.write(2, b"warning \\xff\\nECC_COARSE_READY\\n")
answer = sys.stdin.readline().strip()
Path("answer").write_text(answer)
if answer == "map":
    Path("mapped.json").write_text('{"modules": {"top": {}}}')
    Path("stat.json").write_text('{"area": 123}')
"""
    )
    monkeypatch.setattr(
        runner.utility,
        "get_yosys_runtime",
        lambda: ([sys.executable, str(script)], os.environ.copy()),
    )
    result, built = runner.synthesize(
        workspace, runner.Library({}, "nand", 1, "pdk", "lib"), runner.Limits(1, 1, maximum_bits)
    )
    assert built is step
    assert ((work / "answer").read_text(), result.status, result.version) == (
        answer,
        status,
        "0.70+16",
    )
    assert result.stats == ({"area": 123} if answer == "map" else {})
    assert (
        work / "logs/yosys_estimate/stdout.log"
    ).read_bytes() == b"warning \xff\nECC_COARSE_READY\n"


def test_probe_preserves_environment_merged_output_and_status(tmp_path, monkeypatch):
    monkeypatch.setenv("PARENT_ONLY", "removed")
    script = """
import os, sys
assert not sys.stdin.read()
assert "PARENT_ONLY" not in os.environ
os.write(1, os.environ["FRONTEND"].encode())
os.write(2, b" failed")
sys.exit(7)
"""
    result = invocation.probe(
        [sys.executable, "-c", script], {"FRONTEND": "slang"}, 10, cwd=str(tmp_path)
    )
    assert (result.returncode, result.stdout, result.stderr) == (7, b"slang failed", None)
    assert list(tmp_path.iterdir()) == []


def test_probe_raises_the_original_timeout():
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        invocation.probe(command, os.environ.copy(), timeout=0)
    assert (raised.value.cmd, raised.value.timeout) == (command, 0)
