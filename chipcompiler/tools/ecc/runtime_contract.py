"""Worker-only ECC native binding initialization and capability checks."""

from importlib import import_module

from chipcompiler.data.flow.catalog import build_default_flow_catalog
from chipcompiler.runtime.protocol.termination import is_in_step_worker
from chipcompiler.runtime.spi.tool import ProbeReport

from .native_guard import install_native_crash_guard

# These are native entry points, not ECCToolsModule wrapper names. Check only
# the requested capability so one missing optional component cannot block others.
_REQUIRED = {
    "floorplan.init@1": ("init_fp", "run_simple_fp", "run_fp", "destroy_fp"),
    "placement.macro@1": ("init_fp", "run_macro_placement", "destroy_fp"),
    "clock.tree@1": ("run_cts",),
    "routing.detailed@1": ("init_rt", "run_rt", "destroy_rt"),
    "physical.filler@1": ("init_mj", "insert_filler", "destroy_mj"),
    "extraction.parasitics@1": ("init_rcx", "run_rcx"),
    "timing.signoff@1": ("init_sta", "run_sta", "destroy_sta"),
    "verification.drc@1": ("init_drc", "run_drc", "destroy_drc"),
    "verification.lvs@1": ("init_lvs", "run_lvs", "destroy_lvs"),
    "power.analysis@1": ("init_pw", "run_pw", "destroy_pw"),
    "power.emir@1": ("init_emir", "run_emir", "destroy_emir"),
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
    """Inspect a loaded binding without calling native code or loading a provider."""
    symbols = _REQUIRED.get(capability)
    if symbols is None:
        return ProbeReport(
            available=False, tool_id="ecc", reason=f"Unknown ECC capability {capability}"
        )
    required = ("install_crash_handler_fd", *symbols)
    missing = [name for name in required if not callable(getattr(binding, name, None))]
    if missing:
        return ProbeReport(
            available=False,
            tool_id="ecc",
            reason=f"ECC binding lacks {capability} symbols: {', '.join(missing)}",
        )
    return ProbeReport(available=True, tool_id="ecc")


def prepare_worker_binding(step: str) -> None:
    """Protect the binding before iDB setup, including when ECC supplies another tool's DB."""
    if not is_in_step_worker():
        raise RuntimeError("ECC native initialization requires a step worker")
    binding = import_module("ecc_tools_bin.ecc_py")
    capability = _STEP_CAPABILITIES.get(step)
    if capability:
        report = probe_capability(binding, capability)
        if not report.available:
            raise RuntimeError(report.reason)
    install_native_crash_guard(binding, tool_id="ecc")
