"""Worker-only ECC native binding initialization and capability checks."""

from collections.abc import Container
from importlib import import_module

from chipcompiler.data.flow.catalog import build_default_flow_catalog
from chipcompiler.runtime.protocol.termination import is_in_step_worker
from chipcompiler.runtime.spi.tool import ProbeReport

from .native_guard import install_native_crash_guard

# The binding builds Database.run_* from the same supported_tools registry.
_REQUIRED = {
    "floorplan.init@1": "fp",
    "placement.macro@1": "fp",
    "clock.tree@1": "cts",
    "routing.detailed@1": "rt",
    "physical.filler@1": "mj",
    "extraction.parasitics@1": "rcx",
    "timing.signoff@1": "sta",
    "verification.drc@1": "drc",
    "verification.lvs@1": "lvs",
    "power.analysis@1": "pw",
    "power.emir@1": "emir",
}
_STEP_CAPABILITIES = {
    **{
        step.step_id: step.capability
        for step in build_default_flow_catalog().steps
        if step.tool_id == "ecc"
    },
    "pre_floorplan": "floorplan.init@1",
    "post_floorplan": "floorplan.init@1",
    "power_analysis": "power.analysis@1",
    "emir": "power.emir@1",
}


def probe_capability(binding: object, capability: str) -> ProbeReport:
    """Check the loaded extension's registry without starting a solver."""
    tool = _REQUIRED.get(capability)
    supported = getattr(getattr(binding, "eccdb", None), "supported_tools", None)
    if tool is None:
        reason = f"Unknown ECC capability {capability}"
    elif not callable(getattr(binding, "install_crash_handler_fd", None)):
        reason = "ECC binding lacks install_crash_handler_fd"
    elif not callable(supported):
        reason = "ECC binding lacks eccdb.supported_tools"
    elif not isinstance(tools := supported(), Container) or tool not in tools:
        reason = f"ECC binding lacks {capability} tool: {tool}"
    else:
        return ProbeReport(available=True, tool_id="ecc")
    return ProbeReport(available=False, tool_id="ecc", reason=reason)


def prepare_worker_binding(step: str) -> None:
    """Protect the binding before EccDB setup, including when ECC supplies another tool's DB."""
    if not is_in_step_worker():
        raise RuntimeError("ECC native initialization requires a step worker")
    binding = import_module("ecc_tools_bin.ecc_py")
    capability = _STEP_CAPABILITIES.get(step)
    if capability:
        report = probe_capability(binding, capability)
        if not report.available:
            raise RuntimeError(report.reason)
    install_native_crash_guard(binding, tool_id="ecc")
