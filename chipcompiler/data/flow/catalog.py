"""S7 Runtime Flow Catalog, ResolvedFlowPlan & `ecc capabilities --json`."""

from dataclasses import dataclass
from typing import Any

from chipcompiler.data.tool.manifests import list_tool_manifests


@dataclass(frozen=True)
class FlowStepDescriptor:
    step_id: str
    step_kind: str
    capability: str
    tool_id: str
    optional: bool = False
    depends_on: tuple[str, ...] = ()
    #: Soft (optional) ordering dependencies mirroring ``FlowStepPolicy.uses``:
    #: skipping an optional dependency degrades results without transitively
    #: excluding this step (e.g. skipping ``cts`` in ``no_clock`` flows keeps
    #: ``routing`` enabled).
    optional_depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "step_kind": self.step_kind,
            "capability": self.capability,
            "tool_id": self.tool_id,
            "optional": self.optional,
            "depends_on": list(self.depends_on),
        }
        if self.optional_depends_on:
            payload["optional_depends_on"] = list(self.optional_depends_on)
        return payload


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
    """Build the runtime 17-step RTL2GDS FlowCatalog unified with ``_RTL2GDS_CHAIN``."""
    overrides = provider_overrides or {}
    base_steps = [
        FlowStepDescriptor(
            "synthesis",
            "synthesis",
            "synthesis.rtl@1",
            overrides.get("synthesis", "yosys"),
        ),
        FlowStepDescriptor(
            "pre_floorplan",
            "floorplan",
            "floorplan.init@1",
            overrides.get("pre_floorplan", "ecc"),
            depends_on=("synthesis",),
        ),
        FlowStepDescriptor(
            "macro_placement",
            "macro_placement",
            "placement.macro@1",
            overrides.get("macro_placement", "ecc"),
            depends_on=("pre_floorplan",),
        ),
        FlowStepDescriptor(
            "post_floorplan",
            "floorplan",
            "floorplan.init@1",
            overrides.get("post_floorplan", "ecc"),
            depends_on=("pre_floorplan",),
            optional_depends_on=("macro_placement",),
        ),
        FlowStepDescriptor(
            "placement",
            "placement",
            "placement.global@1",
            overrides.get("placement", "placeopt"),
            depends_on=("post_floorplan",),
        ),
        FlowStepDescriptor(
            "cts",
            "cts",
            "clock.tree@1",
            overrides.get("cts", "placeopt"),
            depends_on=("placement",),
        ),
        # Unified with types.py: routing requires LEGAL placement (supplied by
        # placement/cts) and treats CLOCK_TREE as optional so skipping cts never
        # transitively deletes routing.
        FlowStepDescriptor(
            "routing",
            "routing",
            "routing.detailed@1",
            overrides.get("routing", "placeopt"),
            depends_on=("placement",),
            optional_depends_on=("cts",),
        ),
        FlowStepDescriptor(
            "filler",
            "filler",
            "physical.filler@1",
            overrides.get("filler", "ecc"),
            depends_on=("routing",),
        ),
        FlowStepDescriptor(
            "lvs",
            "lvs",
            "verification.lvs@1",
            overrides.get("lvs", "ecc"),
            depends_on=("filler",),
        ),
        FlowStepDescriptor(
            "drc",
            "drc",
            "verification.drc@1",
            overrides.get("drc", "ecc"),
            depends_on=("filler",),
        ),
        FlowStepDescriptor(
            "antenna_check",
            "antenna_check",
            "physical.filler@1",
            overrides.get("antenna_check", "ecc"),
            depends_on=("filler",),
        ),
        FlowStepDescriptor(
            "post_route_lec",
            "lec",
            "verification.lec@1",
            overrides.get("post_route_lec", "kepler_formal"),
            optional=True,
            depends_on=("filler",),
        ),
        FlowStepDescriptor(
            "rcx",
            "rcx",
            "extraction.parasitics@1",
            overrides.get("rcx", "ecc"),
            depends_on=("filler",),
        ),
        FlowStepDescriptor(
            "sta",
            "sta",
            "timing.signoff@1",
            overrides.get("sta", "ecc"),
            depends_on=("rcx",),
            optional_depends_on=("cts",),
        ),
        FlowStepDescriptor(
            "power_analysis",
            "power_analysis",
            "power.analysis@1",
            overrides.get("power_analysis", "ecc"),
            depends_on=("rcx",),
            optional_depends_on=("cts",),
        ),
        FlowStepDescriptor(
            "emir",
            "emir",
            "power.emir@1",
            overrides.get("emir", "ecc"),
            depends_on=("post_floorplan", "filler", "power_analysis"),
            optional_depends_on=("rcx",),
        ),
        FlowStepDescriptor(
            "harden",
            "harden",
            "physical.filler@1",
            overrides.get("harden", "ecc"),
            depends_on=("filler", "rcx"),
            optional_depends_on=("cts",),
        ),
        FlowStepDescriptor(
            "gds_preview",
            "visualization",
            "layout.render@1",
            overrides.get("gds_preview", "klayout"),
            optional=True,
            depends_on=("filler",),
        ),
    ]
    all_steps = tuple(base_steps) + tuple(extensions)
    return FlowCatalog(flow_name="rtl2gds", steps=all_steps)


def resolve_flow_plan(
    catalog: FlowCatalog,
    *,
    skip_steps: set[str] | None = None,
    enable_optional: set[str] | None = None,
    validate_providers: bool = False,
    extra_manifests: tuple[Any, ...] = (),
) -> ResolvedFlowPlan:
    """Resolve an executable flow plan with full dependency validation & transitive skip closure
    (P1-N04).

    - Rejects duplicate step_ids, unknown depends_on targets, and dependency cycles.
    - Propagates skip/disabled-optional exclusion transitively so downstream steps whose
      dependencies are absent are NEVER left in `required_steps`.
    - Produces `step_order` in deterministic topological order preserving declaration tie-breaks.
    """
    skip = set(skip_steps or ())
    enable = set(enable_optional or ())

    by_id: dict[str, FlowStepDescriptor] = {}
    decl_index: dict[str, int] = {}
    for idx, step in enumerate(catalog.steps):
        if step.step_id in by_id:
            raise ValueError(
                f"Duplicate step_id '{step.step_id}' in flow catalog '{catalog.flow_name}'"
            )
        by_id[step.step_id] = step
        decl_index[step.step_id] = idx

    for step in catalog.steps:
        for dep in (*step.depends_on, *step.optional_depends_on):
            if dep not in by_id:
                raise ValueError(
                    f"Step '{step.step_id}' declares unknown dependency '{dep}' "
                    f"in flow '{catalog.flow_name}'"
                )

    # Topological sort & cycle detection (Kahn's algorithm with declaration-order priority).
    # Both hard (`depends_on`) and soft (`optional_depends_on`) edges enforce ordering,
    # while ONLY hard dependencies propagate transitive skip exclusion.
    all_deps = {
        s.step_id: tuple(dict.fromkeys((*s.depends_on, *s.optional_depends_on)))
        for s in catalog.steps
    }
    in_degree: dict[str, int] = {sid: len(deps) for sid, deps in all_deps.items()}
    dependents: dict[str, list[str]] = {s.step_id: [] for s in catalog.steps}
    for s in catalog.steps:
        for dep in all_deps[s.step_id]:
            dependents[dep].append(s.step_id)

    ready = sorted((sid for sid, deg in in_degree.items() if deg == 0), key=decl_index.__getitem__)
    topo_order: list[str] = []
    while ready:
        cur = ready.pop(0)
        topo_order.append(cur)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=decl_index.__getitem__)

    if len(topo_order) != len(catalog.steps):
        cyclic = sorted(set(by_id) - set(topo_order))
        raise ValueError(
            f"Flow catalog '{catalog.flow_name}' contains a dependency cycle involving {cyclic}"
        )

    # Compute initial inactive set (explicitly skipped + non-enabled optional steps)
    # and propagate transitively to downstream dependents.
    excluded: set[str] = set()
    optional_inactive: list[str] = []
    for sid in topo_order:
        step = by_id[sid]
        if sid in skip:
            excluded.add(sid)
            continue
        if any(dep in excluded for dep in step.depends_on):
            excluded.add(sid)
            if step.optional:
                optional_inactive.append(sid)
            continue
        if step.optional and sid not in enable:
            excluded.add(sid)
            optional_inactive.append(sid)

    manifests_by_id = (
        {m.tool_id: m for m in list_tool_manifests(extra_manifests=extra_manifests)}
        if validate_providers
        else {}
    )

    required: list[str] = []
    order: list[str] = []
    providers: dict[str, str] = {}
    for sid in topo_order:
        if sid in excluded:
            continue
        step = by_id[sid]
        if validate_providers:
            manifest = manifests_by_id.get(step.tool_id)
            if manifest is None:
                raise ValueError(f"Step '{sid}' references unknown tool_id '{step.tool_id}'")
            if step.capability not in manifest.capabilities and not any(
                p.capability == step.capability for p in manifest.provides
            ):
                raise ValueError(
                    f"Tool '{step.tool_id}' does not provide required capability "
                    f"'{step.capability}' for step '{sid}'"
                )
        required.append(sid)
        order.append(sid)
        providers[sid] = step.tool_id

    return ResolvedFlowPlan(
        flow_name=catalog.flow_name,
        required_steps=tuple(required),
        optional_steps=tuple(optional_inactive),
        step_order=tuple(order),
        step_providers=providers,
    )


def build_capabilities_payload() -> dict[str, Any]:
    """Structured payload for `ecc capabilities --json` (S7)."""
    manifests = list_tool_manifests()
    catalog = build_default_flow_catalog()
    plan = resolve_flow_plan(catalog, validate_providers=True)
    return {
        "schema_version": 1,
        "tools": [m.to_dict() for m in manifests],
        "flows": [catalog.to_dict()],
        "default_plan": plan.to_dict(),
    }
