"""S7 Runtime Flow Catalog, ResolvedFlowPlan & `ecc capabilities --json`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from chipcompiler.tools.registry import list_tool_manifests


@dataclass(frozen=True)
class FlowStepDescriptor:
    step_id: str
    step_kind: str
    capability: str
    tool_id: str
    optional: bool = False
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "step_kind": self.step_kind,
            "capability": self.capability,
            "tool_id": self.tool_id,
            "optional": self.optional,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class FlowCatalog:
    flow_name: str
    steps: tuple[FlowStepDescriptor, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "flow_name": self.flow_name,
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass(frozen=True)
class ResolvedFlowPlan:
    flow_name: str
    required_steps: tuple[str, ...]
    optional_steps: tuple[str, ...]
    step_order: tuple[str, ...]
    step_providers: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "flow_name": self.flow_name,
            "required_steps": list(self.required_steps),
            "optional_steps": list(self.optional_steps),
            "step_order": list(self.step_order),
            "step_providers": dict(self.step_providers),
        }


def build_default_flow_catalog(
    *,
    provider_overrides: dict[str, str] | None = None,
    extensions: tuple[FlowStepDescriptor, ...] = (),
) -> FlowCatalog:
    """Build the runtime FlowCatalog dynamically from registered tool manifests + extensions."""
    overrides = provider_overrides or {}
    base_steps = [
        FlowStepDescriptor("synthesis", "synthesis", "synthesis.rtl@1", overrides.get("synthesis", "yosys")),
        FlowStepDescriptor("init_floorplan", "floorplan", "floorplan.init@1", overrides.get("init_floorplan", "ecc"), depends_on=("synthesis",)),
        FlowStepDescriptor("macro_placement", "macro_placement", "placement.macro@1", overrides.get("macro_placement", "ecc"), depends_on=("init_floorplan",)),
        FlowStepDescriptor("placement", "placement", "placement.global@1", overrides.get("placement", "dreamplace"), depends_on=("macro_placement",)),
        FlowStepDescriptor("cts", "cts", "clock.tree@1", overrides.get("cts", "ecc"), depends_on=("placement",)),
        FlowStepDescriptor("timing_optimization", "timing_optimization", "timing.repair@1", overrides.get("timing_optimization", "sizer"), depends_on=("cts",)),
        FlowStepDescriptor("routing", "routing", "routing.detailed@1", overrides.get("routing", "ecc"), depends_on=("timing_optimization",)),
        FlowStepDescriptor("filler", "filler", "physical.filler@1", overrides.get("filler", "ecc"), depends_on=("routing",)),
        FlowStepDescriptor("rcx", "rcx", "extraction.parasitics@1", overrides.get("rcx", "ecc"), depends_on=("filler",)),
        FlowStepDescriptor("sta", "sta", "timing.signoff@1", overrides.get("sta", "ecc"), depends_on=("rcx",)),
        FlowStepDescriptor("drc", "drc", "verification.drc@1", overrides.get("drc", "ecc"), depends_on=("filler",)),
        FlowStepDescriptor("lvs", "lvs", "verification.lvs@1", overrides.get("lvs", "ecc"), depends_on=("filler",)),
        FlowStepDescriptor("post_route_lec", "lec", "verification.lec@1", overrides.get("post_route_lec", "kepler_formal"), optional=True, depends_on=("routing",)),
        FlowStepDescriptor("gds_preview", "visualization", "layout.render@1", overrides.get("gds_preview", "klayout"), optional=True, depends_on=("filler",)),
    ]
    all_steps = tuple(base_steps) + tuple(extensions)
    return FlowCatalog(flow_name="rtl2gds", steps=all_steps)


def resolve_flow_plan(
    catalog: FlowCatalog,
    *,
    skip_steps: set[str] | None = None,
    enable_optional: set[str] | None = None,
) -> ResolvedFlowPlan:
    skip = skip_steps or set()
    enable = enable_optional or set()
    required: list[str] = []
    optional: list[str] = []
    order: list[str] = []
    providers: dict[str, str] = {}

    for step in catalog.steps:
        if step.step_id in skip:
            continue
        if step.optional and step.step_id not in enable:
            optional.append(step.step_id)
            continue
        required.append(step.step_id)
        order.append(step.step_id)
        providers[step.step_id] = step.tool_id

    return ResolvedFlowPlan(
        flow_name=catalog.flow_name,
        required_steps=tuple(required),
        optional_steps=tuple(optional),
        step_order=tuple(order),
        step_providers=providers,
    )


def build_capabilities_payload() -> dict[str, Any]:
    """Structured payload for `ecc capabilities --json` (S7)."""
    manifests = list_tool_manifests()
    catalog = build_default_flow_catalog()
    plan = resolve_flow_plan(catalog)
    return {
        "schema_version": 1,
        "tools": [m.to_dict() for m in manifests],
        "flows": [catalog.to_dict()],
        "default_plan": plan.to_dict(),
    }
