"""Step-specific evidence for the dashboard. No score or gate assignments."""

from math import isfinite
from pathlib import Path
from typing import TypeGuard

from chipcompiler.analysis.qor.evidence import local_feature
from chipcompiler.analysis.qor.physical import select_dr
from chipcompiler.data.workspace.models import WorkspaceStep
from chipcompiler.tools.ecc.phase_actions import ACTION_STEPS
from chipcompiler.utility import json_read

_ROWS = ("row_area", "usable_row_area", "std_cell_demand_area")
_MACROS = (
    "placed_macros",
    "unplaced_macros",
    "macro_overlap_pairs",
    "macro_halo_conflicts",
    "macro_outside_core_area",
)
_LAYOUT = {
    "pre_floorplan": (
        "core_bounding_width",
        "core_bounding_height",
        "unplaced_macros",
        "unplaced_io_pins",
        *_ROWS,
    ),
    "macro_placement": _MACROS,
    "post_floorplan": (*_ROWS, "unplaced_io_pins", *_MACROS),
    "placement": ("unplaced_std_cells", "outside_die_area", "overlap_excess_area"),
    "legalization": (
        "unplaced_std_cells",
        "overlap_excess_area",
        "std_cell_blocked_area",
        "std_cell_outside_core_area",
        "std_cell_off_row_area",
        "outside_die_area",
        "unplaced_macros",
    ),
    "timing_optimization": ("unplaced_std_cells", "overlap_excess_area", "outside_die_area"),
    "filler": (
        "filler_count",
        "filler_area",
        "uncovered_row_area",
        "overlap_excess_area",
        "outside_die_area",
    ),
}
_FIELDS = {
    "filler": ("inserted_count", "inserted_area_um2", "unfilled_sites", "short_gaps"),
    "antenna_check": (
        "pins_missing_antenna_info",
        "partial_areas_dropped",
        "skipped_segments",
        "conductors_out_of_range",
    ),
}
_TITLE = {
    "filler_count": "Placed core spacers",
    "filler_area": "Core spacer union area",
    "inserted_count": "Inserted fillers (iMJ)",
    "inserted_area_um2": "Inserted filler area (iMJ)",
    "short_gaps": "Gaps shorter than smallest filler",
    "unfilled_sites": "Remaining sites (iMJ)",
    "overlap_excess_area": "Placed area minus union",
    "outside_die_area": "Placed union outside die",
    "uncovered_row_area": "Uncovered usable row area",
    "fixed_placement_changes": "Fixed placement changes (matched)",
    "displacement_p95_um": "P95 Manhattan displacement",
    "displacement_max_um": "Maximum Manhattan displacement",
    "active_nets_connected": "Active nets connected (iRT)",
    "technology_is_synthetic": "Synthetic technology",
    "computed_total_uw": "Dynamic + leakage power",
    "operating_voltage_v": "Operating voltage",
    "target_unmet_count": "Clocks above skew target",
    "requested_count": "Sizing requests",
    "accepted_count": "Sizing changes accepted",
}


def _number(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and value >= 0
    )


def _unit(key: str) -> str:
    if key.endswith(("_area", "_um2")):
        return "um^2"
    if key.endswith(("_um", "_width", "_height", "_wire_length")):
        return "um"
    for suffix, unit in (("_ns", "ns"), ("_uw", "uW"), ("_v", "V"), ("_percent", "%"), ("_a", "A")):
        if key.endswith(suffix):
            return unit
    return "count"


def _local(step: WorkspaceStep, path: Path | None) -> tuple[str, dict]:
    candidate = local_feature(step, path)
    if not candidate or not step.directory:
        return "", {}
    data = json_read(candidate)
    return candidate.relative_to(step.directory).as_posix(), data if isinstance(data, dict) else {}


def phase_records(step: WorkspaceStep) -> list[dict]:
    name = step.name
    if name not in {
        *_LAYOUT,
        *ACTION_STEPS,
        *_FIELDS,
        "cts",
        "routing",
        "rcx",
        "sta",
        "power_analysis",
        "emir",
        "harden",
        "lvs",
    }:
        return []
    feature_path = step.feature.step
    if not feature_path and step.feature.dir:
        feature_path = step.feature.dir / f"{name}.step.json"
    step_path, data = _local(step, feature_path)
    run = data.get("run")
    if isinstance(run, dict) and run.get("state") not in (None, "Success"):
        return []
    raw_section = data.get(name)
    section = raw_section if isinstance(raw_section, dict) else {}
    records = []

    def add(
        path: str,
        selector: str,
        value,
        key: str,
        *,
        title: str = "",
        aggregation: str = "",
        flag: bool = False,
    ):
        if flag:
            if type(value) is not bool:
                return
            value = int(value)
        if not path or not _number(value):
            return
        unit = "bool" if flag else _unit(key)
        if unit == "count" and type(value) is not int:
            return
        source = {"kind": "feature", "path": path, "selector": selector}
        if aggregation:
            source["aggregation"] = aggregation
        records.append(
            {
                "id": f"{name}_{key}",
                "display_name": title or _TITLE.get(key, key.replace("_", " ").capitalize()),
                "value": value,
                "unit": unit,
                "category": {
                    "cts": "clock_robustness_dfm",
                    "sta": "timing",
                    "power_analysis": "power_integrity",
                    "emir": "power_integrity",
                }.get(name, "routability_physical"),
                "direction": "trend_only",
                "scope": name,
                "corner": None,
                "project_role": "trend",
                "step_role": "primary",
                "analysis_group": f"{name}_phase_results",
                "rating": {"gate": False, "score": False, "trend": True},
                "confidence": "high",
                "source": source,
            }
        )

    def fields(parent, prefix: str, keys: tuple[str, ...], label: str = ""):
        if isinstance(parent, dict):
            for key in keys:
                if key == "total_wire_length" and section.get("wirelength_unit", "um") != "um":
                    continue
                add(step_path, f"{prefix}/{key}", parent.get(key), label + key)

    if name in {"preplace", "timing_optimization"}:
        fields(
            data.get("sizer"),
            "/sizer",
            ("before_slew_violating_pins", "after_slew_violating_pins", "hold_buffers_inserted"),
            "sizer_",
        )
    if name == "diff_opt" and isinstance(data.get("actions"), dict):
        for key in ("terminal_legal", "buffer_commit_skipped"):
            add(step_path, "/actions/" + key, data["actions"].get(key), key, flag=True)
    if name in ACTION_STEPS:
        fields(
            data.get("actions"),
            "/actions",
            (
                "buffer_actions_accepted",
                "buffer_actions_requested",
                "accepted_count",
                "requested_count",
                "changed_masters",
                "added_instances",
                "removed_instances",
                "matched_instances",
                "fixed_placement_changes",
                "displacement_samples",
                "displacement_p95_um",
                "displacement_max_um",
            ),
        )
    if name in _LAYOUT:
        db_path, db = _local(step, getattr(step.feature, "db", None))
        layout = db.get("Design Layout")
        if isinstance(layout, dict):
            for key in _LAYOUT[name]:
                if key.startswith("macro_") and layout.get("placed_macros") == 0:
                    continue
                add(db_path, "/Design Layout/" + key, layout.get(key), key)
    if name in _FIELDS:
        fields(section, "/" + name, _FIELDS[name])
    elif name == "cts":
        quality = section.get("timing_quality")
        if isinstance(quality, dict) and quality.get("availability") == "available":
            fields(quality, "/cts/timing_quality", ("target_unmet_count", "clock_count"))
    elif name == "routing":
        final = select_dr(section)
        if final and final.selection == "committed":
            fields(section, "/routing", ("committed_dr_iter",))
        add(
            step_path,
            "/routing/active_nets_connected",
            section.get("active_nets_connected"),
            "active_nets_connected",
            flag=True,
        )
        stages = section.get("stage_measured")
        if isinstance(stages, dict) and stages.get("VR") is True:
            fields(
                section.get("VR"),
                "/routing/VR",
                (
                    "among_net_total_violation_num",
                    "within_net_total_violation_num",
                    "total_wire_length",
                    "total_patch_num",
                ),
                "vr_",
            )
    elif name == "lvs":
        prefix = "/lvs" if isinstance(data.get("lvs"), dict) else ""
        rows = (section if prefix else data).get("connectivity")
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            if isinstance(row, dict) and row.get("connectivity") == "Routing":
                for key in ("open", "short"):
                    fields(
                        row.get(key),
                        f"{prefix}/connectivity/{index}/{key}",
                        ("count",),
                        f"routing_{key}_",
                    )
                break
    elif name in ("rcx", "sta"):
        metrics = section.get("signoff_metrics")
        if isinstance(metrics, dict):
            fields(
                metrics.get("coverage"),
                f"/{name}/signoff_metrics/coverage",
                ("available_count", "missing_count", "unparseable_count", "expected_count"),
                "coverage_",
            )
    elif name == "power_analysis":
        power = data.get("power_summary")
        if isinstance(power, dict):
            dynamic, leakage = power.get("dynamic_uw"), power.get("leakage_uw")
            if _number(dynamic) and _number(leakage):
                add(
                    step_path,
                    "/power_summary",
                    dynamic + leakage,
                    "computed_total_uw",
                    aggregation="dynamic_uw + leakage_uw",
                )
        fields(data, "", ("operating_voltage_v",))
    elif name == "emir":
        for key in ("technology_is_synthetic", "exploratory"):
            add(step_path, "/emir/" + key, section.get(key), key, flag=True)
        em = section.get("em_summary")
        fields(
            em,
            "/emir/em_summary",
            ("applicable", "evaluated", "no_rule", "invalid_input", "excluded"),
            "em_",
        )
        if isinstance(em, dict) and _number(em.get("applicable")) and em["applicable"] > 0:
            fields(em, "/emir/em_summary", ("coverage_percent",), "em_")
        supply = section.get("supply_coverage")
        fields(
            supply,
            "/emir/supply_coverage",
            (
                "unmapped_power_current_a",
                "unmapped_ground_current_a",
                "supplies_without_both_contacts",
            ),
            "pg_",
        )
        if (
            isinstance(supply, dict)
            and _number(supply.get("total_explicit_supply_power_w"))
            and supply["total_explicit_supply_power_w"] > 0
        ):
            fields(supply, "/emir/supply_coverage", ("coverage_percent",), "pg_")
    elif name == "harden":
        readable = section.get("readable")
        if isinstance(readable, dict):
            for view in ("gds", "lef", "lib"):
                add(
                    step_path,
                    "/harden/readable/" + view,
                    readable.get(view),
                    view + "_readable",
                    flag=True,
                )
    return records


def readable_views(step: WorkspaceStep) -> dict[str, bool]:
    """Check nonempty readable contents, independently of presence and signoff."""
    result: dict[str, bool] = {}
    if not step.output.dir or not step.directory:
        return result
    try:
        root = Path(step.output.dir).resolve()
        if not root.is_relative_to(step.directory.resolve()):
            return result
    except (OSError, RuntimeError, ValueError):
        return result
    for view in ("gds", "lef", "lib"):
        path = getattr(step.output, view, None)
        try:
            if not path:
                paths = list(root.glob("*." + view))
                if len(paths) != 1:
                    continue
                path = paths[0]
            path = Path(path)
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            with path.open("rb") as source:
                result[view] = bool(source.read(1))
        except (OSError, RuntimeError):
            result[view] = False
    return result


def phase_details(step: WorkspaceStep) -> list[dict]:
    """Bounded drill-down. Keep positions and original field names for verification."""
    if step.name not in {"cts", "emir", "rcx", "sta", "routing", "lvs"}:
        return []
    path, data = _local(step, step.feature.step)
    run = data.get("run")
    if not path or (isinstance(run, dict) and run.get("state") not in (None, "Success")):
        return []
    section = data.get(step.name)
    section = section if isinstance(section, dict) else {}
    details = []

    def table(label, selector, rows, keys):
        if not isinstance(rows, list) or not rows:
            return
        items = []
        for index, row in enumerate(rows[:32]):
            if not isinstance(row, dict):
                continue
            cells = {
                key: row[key]
                for key in keys
                if isinstance(row.get(key), (int, float, str, bool))
                and (not isinstance(row[key], float) or isfinite(row[key]))
            }
            if cells:
                items.append({"index": index, "fields": cells})
        if items:
            details.append(
                {
                    "id": f"{step.name}_{label}",
                    "presentation": "phase_table",
                    "summary": {"rows": items, "total": len(rows), "truncated": len(rows) > 32},
                    "feature_source": {"kind": "feature", "path": path, "selector": selector},
                }
            )

    if step.name == "cts":
        quality = section.get("timing_quality")
        if isinstance(quality, dict) and quality.get("availability") == "available":
            table(
                "clocks",
                "/cts/timing_quality/clocks",
                quality.get("clocks"),
                (
                    "clock",
                    "sink_count",
                    "target_skew_ns",
                    "initial_skew_ns",
                    "optimized_skew_ns",
                    "max_insertion_latency_ns",
                    "target_met",
                ),
            )
    elif step.name == "emir":
        table(
            "worst_rails",
            "/emir/ir_worst_nets",
            section.get("ir_worst_nets"),
            (
                "net",
                "ideal_voltage_v",
                "voltage_v",
                "drop_mv",
                "drop_percent",
                "x_um",
                "y_um",
                "layer",
            ),
        )
    elif step.name in ("rcx", "sta"):
        signoff = section.get("signoff_metrics")
        if isinstance(signoff, dict):
            field = "corners" if step.name == "sta" else "rc_corners"
            table(
                "corner_coverage",
                f"/{step.name}/signoff_metrics/{field}",
                signoff.get(field),
                (
                    "sta_corner",
                    "rc_corner",
                    "availability",
                    "reason",
                    "total_capacitance_ff",
                    "coupling_capacitance_ff",
                    "total_resistance_ohm",
                ),
            )
    elif step.name == "routing":
        final = select_dr(section)
        if final:
            counts = final.row.get("routing_violation_num_map")
            if isinstance(counts, dict):
                layers = sorted(
                    ((key, value) for key, value in counts.items() if _number(value) and value > 0),
                    key=lambda item: -item[1],
                )
                if layers:
                    details.append(
                        {
                            "id": "routing_dr_hotspots",
                            "presentation": "phase_table",
                            "summary": {
                                "rows": [
                                    {"fields": {"layer": layer, "violations": n}}
                                    for layer, n in layers[:32]
                                ],
                                "total": len(layers),
                                "truncated": len(layers) > 32,
                            },
                            "feature_source": {
                                "kind": "feature",
                                "path": path,
                                "selector": f"/routing/DR/{final.index}/routing_violation_num_map",
                            },
                        }
                    )
    elif step.name == "lvs":
        table(
            "entity_counts",
            "/lvs/entity" if isinstance(data.get("lvs"), dict) else "/entity",
            (section if isinstance(data.get("lvs"), dict) else data).get("entity"),
            ("entity", "netlist", "def", "difference"),
        )
    return details
