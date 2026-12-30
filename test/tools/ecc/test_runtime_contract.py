"""Worker initialization must detect an incompatible wheel before touching design data."""

import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.data.tool.manifests import get_tool_manifest
from chipcompiler.runtime.protocol.termination import in_step_worker
from chipcompiler.runtime.spi.tool import ProbeReport
from chipcompiler.tools.ecc import runtime_contract


def test_control_process_never_imports_the_binding():
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
from chipcompiler.tools.ecc.runtime_contract import prepare_worker_binding
try:
    prepare_worker_binding("power_analysis")
except RuntimeError as exc:
    assert "step worker" in str(exc)
else:
    raise AssertionError("native initialization was allowed in the parent")
assert "ecc_tools_bin.ecc_py" not in sys.modules
""",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_all_manifest_capabilities_have_a_native_probe():
    manifest = get_tool_manifest("ecc")
    assert manifest is not None
    from importlib import import_module

    binding = import_module("ecc_tools_bin.ecc_py")
    for capability in manifest.capabilities:
        assert runtime_contract.probe_capability(binding, capability) == ProbeReport(
            available=True, tool_id="ecc"
        )
    assert runtime_contract.probe_capability(Mock(), "power.emir@2") == ProbeReport(
        available=False, tool_id="ecc", reason="Unknown ECC capability power.emir@2"
    )


@pytest.mark.parametrize(
    ("step", "symbol"),
    [
        ("emir", "emir"),
        ("macro_placement", "fp"),
        ("power_analysis", "pw"),
        ("sta", "install_crash_handler_fd"),
    ],
)
def test_incompatible_binding_fails_before_execution(monkeypatch, step, symbol):
    monkeypatch.delenv("ECOS_CRASH_PIPE_FD", raising=False)
    binding = Mock()
    binding.eccdb.supported_tools.return_value = []
    if symbol == "install_crash_handler_fd":
        binding.install_crash_handler_fd = None
    monkeypatch.setitem(sys.modules, "ecc_tools_bin.ecc_py", binding)
    with in_step_worker(), pytest.raises(RuntimeError, match=symbol):
        runtime_contract.prepare_worker_binding(step)


def test_probe_does_not_call_a_solver_or_require_unrelated_capabilities(monkeypatch):
    monkeypatch.delenv("ECOS_CRASH_PIPE_FD", raising=False)
    solve = Mock()
    install = Mock(return_value=True)
    binding = SimpleNamespace(
        install_crash_handler=install,
        install_crash_handler_fd=Mock(),
        eccdb=SimpleNamespace(supported_tools=lambda: ["pw"]),
        init_pw=Mock(),
        run_pw=solve,
        destroy_pw=Mock(),
    )
    monkeypatch.setitem(sys.modules, "ecc_tools_bin.ecc_py", binding)
    with in_step_worker():
        runtime_contract.prepare_worker_binding("power_analysis")
    install.assert_called_once()
    assert install.call_args.args == ("", True)
    solve.assert_not_called()
