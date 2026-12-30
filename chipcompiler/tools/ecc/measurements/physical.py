from csv import reader as csv_reader
from math import ceil, isfinite
from pathlib import Path

from chipcompiler.analysis.qor.evidence import feature_data
from chipcompiler.analysis.qor.physical import measured_la, select_dr
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)


def _scaled_qor_number(value, scale: float = 1.0):
    number = _qor_number(value)
    if number is None:
        return None

    scaled = float(number) * scale
    if not isfinite(scaled):
        return None
    if scale == 1.0:
        return int(scaled) if float(scaled).is_integer() else scaled

    rounded = round(scaled, 6)
    return int(rounded) if float(rounded).is_integer() else rounded


def _add_number_metric(metrics: dict, key: str, value, scale: float = 1.0) -> None:
    number = _scaled_qor_number(value, scale=scale)
    if number is not None:
        metrics[key] = number


def _route_layer_sort_key(layer: str) -> tuple[int, float | str, str]:
    layer_index = _qor_number(layer)
    if layer_index is None:
        return (1, layer, layer)
    return (0, float(layer_index), layer)


def _route_layer_metrics(route: dict, source_file) -> dict:
    la = measured_la(route)
    selected = select_dr(route)
    dr = selected.row if selected else {}

    la_maps = {
        "demand": la.get("routing_demand_map"),
        "overflow": la.get("routing_overflow_map"),
        "wirelength": la.get("routing_wire_length_map"),
        "via_count": la.get("cut_via_num_map"),
    }
    dr_maps = {
        "wirelength": dr.get("routing_wire_length_map"),
        "via_count": dr.get("cut_via_num_map"),
        "violation_count": dr.get("routing_violation_num_map"),
        "patch_count": dr.get("routing_patch_num_map"),
    }
    la_maps = {
        name: {str(layer): value for layer, value in values.items()}
        for name, values in la_maps.items()
        if isinstance(values, dict)
    }
    dr_maps = {
        name: {str(layer): value for layer, value in values.items()}
        for name, values in dr_maps.items()
        if isinstance(values, dict)
    }
    layers = sorted(
        {layer for values in (*la_maps.values(), *dr_maps.values()) for layer in values},
        key=_route_layer_sort_key,
    )

    records: list[dict[str, object]] = []
    for layer in layers:
        record: dict[str, object] = {"layer": layer}
        layer_index = _qor_number(layer)
        if layer_index is not None:
            record["layer_index"] = layer_index

        la_record = {
            name: number
            for name, values in la_maps.items()
            if (number := _qor_number(values.get(layer))) is not None
        }
        if la_record:
            record["la"] = la_record

        dr_record = {
            name: number
            for name, values in dr_maps.items()
            if (number := _qor_number(values.get(layer))) is not None
        }
        if dr_record:
            record["dr"] = dr_record
        records.append(record)

    return {
        "schema_version": 1,
        "source_file": str(source_file),
        "final_dr_iteration": _qor_number(dr.get("iter")),
        "layers": records,
    }


def _map_csv_statistics(source_file) -> dict:
    path = Path(source_file) if source_file else None
    statistics = {
        "source_file": str(path) if path is not None else "",
        "available": path is not None and path.is_file(),
    }
    if path is None or not path.is_file():
        statistics["available"] = False
        return statistics

    values = []
    row_count = 0
    column_count = 0
    try:
        with path.open(newline="", encoding="utf-8") as file:
            for row in csv_reader(file):
                if not row:
                    continue
                row_count += 1
                column_count = max(column_count, len(row))
                values.extend(number for value in row if (number := _qor_number(value)) is not None)
    except (OSError, UnicodeDecodeError):
        statistics["available"] = False
        return statistics

    statistics.update(
        {
            "row_count": row_count,
            "column_count": column_count,
            "value_count": len(values),
        }
    )
    if not values:
        return statistics

    max_value = max(values)
    nonzero_count = sum(value != 0 for value in values)
    top_count = max(1, ceil(len(values) * 0.05))
    top_values = sorted(values, reverse=True)[:top_count]
    high_bin_threshold = max_value * 0.9
    high_bin_count = sum(value >= high_bin_threshold for value in values) if max_value > 0 else 0
    statistics.update(
        {
            "nonzero_count": nonzero_count,
            "nonzero_ratio": nonzero_count / len(values),
            "max": max_value,
            "top_5_percent_average": sum(top_values) / len(top_values),
            "high_bin_threshold": high_bin_threshold,
            "high_bin_count": high_bin_count,
            "high_bin_ratio": high_bin_count / len(values),
        }
    )
    return statistics


def _place_map_metrics(map_data: dict, source_file) -> dict:
    records = []
    congestion = map_data.get("Congestion", {})
    congestion = congestion if isinstance(congestion, dict) else {}
    congestion_maps = congestion.get("map", {})
    congestion_maps = congestion_maps if isinstance(congestion_maps, dict) else {}
    for metric, directions in sorted(congestion_maps.items()):
        if not isinstance(directions, dict):
            continue
        for direction, csv_path in sorted(directions.items()):
            if not isinstance(csv_path, (str, Path)) or not csv_path:
                continue
            records.append(
                {
                    "group": "congestion",
                    "metric": metric,
                    "direction": direction,
                    **_map_csv_statistics(csv_path),
                }
            )

    density = map_data.get("Density", {})
    density = density if isinstance(density, dict) else {}
    for group, maps in sorted(density.items()):
        if not isinstance(maps, dict):
            continue
        for metric, csv_path in sorted(maps.items()):
            if not isinstance(csv_path, (str, Path)) or not csv_path:
                continue
            records.append(
                {
                    "group": group,
                    "metric": metric,
                    **_map_csv_statistics(csv_path),
                }
            )

    return {
        "schema_version": 1,
        "source_file": str(source_file),
        "top_average_definition": "mean of the highest 5 percent of valid bins",
        "high_bin_definition": "valid bins at or above 90 percent of the map peak",
        "maps": records,
    }


def build_metrics_db(workspace: Workspace, step: EccStep) -> dict:
    # db summary matrics
    metrics = {}

    metrics["Tool"] = step.tool

    data = feature_data(step, getattr(step.feature, "db", "") or "")
    if isinstance(data, dict):
        layout = data.get("Design Layout", {})
        statistics = data.get("Design Statis", {})
        layout = layout if isinstance(layout, dict) else {}
        statistics = statistics if isinstance(statistics, dict) else {}

        for label, key, decimals in (
            ("Die area [μm^2]", "die_area", 3),
            ("Core area [μm^2]", "core_area", 3),
            ("Die width [um]", "die_bounding_width", None),
            ("Die height [um]", "die_bounding_height", None),
            ("Die util", "die_usage", None),
            ("Core util", "core_usage", None),
            ("die_physical_occupancy", "die_physical_occupancy", None),
            ("core_physical_occupancy", "core_physical_occupancy", None),
            ("effective_std_cell_utilization", "std_cell_utilization", None),
        ):
            value = _qor_number(layout.get(key))
            if value is None:
                continue
            if decimals is not None:
                value = round(value, decimals)
            metrics[label] = f"{value}"

        for label, key in (
            ("Total io pins", "num_iopins"),
            ("Total instances", "num_instances"),
            ("Total nets", "num_nets"),
        ):
            _add_number_metric(metrics, label, statistics.get(key))

        instances = data.get("Instances", {})
        instances = instances if isinstance(instances, dict) else {}
        for metric_id, instance_kind, key in (
            ("instance_area", "total", "area"),
            ("macro_count", "macros", "num"),
            ("macro_area", "macros", "area"),
            ("std_cell_count", "logic", "num"),
            ("std_cell_area", "logic", "area"),
            ("clock_count", "clock", "num"),
            ("clock_area", "clock", "area"),
            ("io_pad_count", "iopads", "num"),
            ("io_pad_area", "iopads", "area"),
        ):
            values = instances.get(instance_kind, {})
            if isinstance(values, dict):
                _add_number_metric(metrics, metric_id, values.get(key))

    return metrics


def _design_dbu(step: WorkspaceStep) -> float | None:
    """Database units per um recorded in the design summary of *step*."""
    data = feature_data(step, getattr(step.feature, "db", "") or "")
    layout = data.get("Design Layout") if isinstance(data, dict) else None
    dbu = layout.get("design_dbu") if isinstance(layout, dict) else None
    return (
        float(dbu)
        if isinstance(dbu, (int, float))
        and not isinstance(dbu, bool)
        and dbu > 0
        and float(dbu).is_integer()
        else None
    )
