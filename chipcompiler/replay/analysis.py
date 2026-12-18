"""Freeze spatial analysis results in the producing Replay attempt.

Coordinates are native DBU. Reports without geometry retain exact instance/net
names for resolution against this attempt's final scene; no guessed positions.
"""

import csv
import hashlib
import logging
import math
import zlib
from collections import defaultdict
from pathlib import Path

from chipcompiler.data.types import SkippableStepEnum, StepEnum, inserted_step_kind
from chipcompiler.replay.harden import lef_views, liberty_views
from chipcompiler.replay.reports import deliverables, formal, rcx
from chipcompiler.replay.storage import (
    atomic_json,
    current_artifact,
    read_json,
    sanitize_floats,
    within,
)
from chipcompiler.tools.ecc.artifact_resolvers import (
    ANTENNA_VIOLATIONS,
    resolve_drc_violations,
    resolve_lvs_detail,
    resolve_power_dataset,
)
from chipcompiler.utility.compressed_io import open_text_maybe_gzip

logger = logging.getLogger(__name__)


def compact_analysis(views: list, unavailable: list) -> dict:
    nets, instances = {}, {}
    for view in views:
        if view["kind"] in {"ir", "em"}:
            # Solver mesh nodes/edges are genuine analysis locations, not native
            # wire rectangles. Keep their positions and plotted values only.
            for item in view["items"]:
                item["details"] = {
                    key: value for key, value in item.get("details", {}).items() if key == "layer"
                }
        if view["kind"] not in {"rcx", "power"}:
            continue
        is_net = view["kind"] == "rcx"
        names = nets if is_net else instances
        field = "net_ref" if is_net else "instance_ref"
        view["items"] = [
            {field: names.setdefault(item["label"], len(names)), "value": item["value"]}
            for item in view["items"]
        ]
    return {
        "schema": "ecos.replay.analysis.v2",
        "nets": list(nets),
        "instances": list(instances),
        "views": views,
        "unavailable": unavailable,
    }


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite analysis value")
    return number


def _box(value):
    if len(value) != 4 or any(type(x) is not int for x in value):
        raise ValueError("Analysis rectangles must be integer DBU")
    if value[0] > value[2] or value[1] > value[3]:
        raise ValueError("Inverted analysis rectangle")
    return value


def _view(label, kind, items, *, unit="", summary=None):
    return {"label": label, "kind": kind, "unit": unit, "items": items, "summary": summary or {}}


def violations(path, kind):
    document = read_json(path, optional_floats=True)
    rows = document if kind == "drc" else document.get("violations", [])
    groups = defaultdict(list)
    for row in rows:
        details = {
            key: value
            for key, value in row.items()
            if key not in {"type", "shape", "shapes", "location", "net", "instance"}
        }
        item = {"label": str(row.get("type", kind)), "details": details, "bboxes": []}
        if kind == "drc":
            item["bboxes"] = [_box(row["shape"][:4])]
            item["nets"] = row.get("net") or []
        elif kind == "lvs":
            item["bboxes"] = [_box(shape["rect"]) for shape in row.get("shapes", [])]
            item["instances"] = [row["instance"]] if row.get("instance") else []
            item["nets"] = [row["net"]] if row.get("net") else []
        else:
            location = row.get("location")
            if location:
                item["bboxes"] = [_box([location[k] for k in ("lx", "ly", "hx", "hy")])]
            item["instances"] = [row["instance"]] if row.get("instance") else []
            item["nets"] = [row["net"]] if row.get("net") else []
            item["value"] = _number(row["ratio"])
        groups[item["label"]].append(item)
    summary = {"reported_violations": len(rows)}
    if kind == "antenna":
        summary.update(document.get("antenna_check", {}))
    return [
        _view(f"{kind.upper()} · {label}", kind, items, summary=summary)
        for label, items in sorted(groups.items())
    ] or [_view(kind.upper(), kind, [], summary=summary)]


def timing(path):
    document = read_json(path, optional_floats=True)
    groups = defaultdict(list)
    for row in document.get("paths", []):
        item = {
            "label": f"{row.get('start_point', '?')} → {row.get('end_point', '?')}",
            "value": _number(row["slack_ns"]),
            "details": {
                **{
                    key: row[key]
                    for key in (
                        "analysis_type",
                        "start_point",
                        "end_point",
                        "slack_ns",
                        "arrival_ns",
                        "required_ns",
                    )
                    if key in row
                },
                "stages": [
                    {
                        key: stage[key]
                        for key in ("instance", "pin", "kind", "incremental_delay_ns")
                        if key in stage
                    }
                    for stage in row.get("stages", [])
                ],
            },
        }
        groups[row.get("analysis_type", "timing")].append(item)
    corner = document.get("corner", path.parent.name)
    return [
        _view(
            f"{corner} · {kind}",
            "timing",
            items,
            unit="ns",
            summary={"reported_paths": len(items), "path_limit": document.get("path_limit")},
        )
        for kind, items in sorted(groups.items())
    ]


def power(path, *, digest=None):
    with open_text_maybe_gzip(path, digest=digest) as stream:
        reader = csv.DictReader(
            (line for line in stream if line.strip() and not line.lstrip().startswith("#")),
            delimiter="\t",
        )
        columns = reader.fieldnames or []
        derive_total = "total_power_w" not in columns and {
            "internal_power_w",
            "switching_power_w",
            "leakage_power_w",
        } <= set(columns)
        components = {
            key: []
            for key in ("total", "internal", "switching", "leakage")
            if f"{key}_power_w" in columns or (key == "total" and derive_total)
        }
        has_window = "window_index" in columns
        for row in reader:
            if has_window and row["window_index"] != "0":
                break
            if "lx" in columns:
                _box([int(row[key]) for key in ("lx", "ly", "hx", "hy")])
            if derive_total:
                values = {
                    key: _number(row[f"{key}_power_w"])
                    for key in ("internal", "switching", "leakage")
                }
                values["total"] = values["internal"] + values["switching"] + values["leakage"]
                for component, items in components.items():
                    items.append({"label": row["instance_name"], "value": values[component]})
            else:
                for component, items in components.items():
                    items.append(
                        {
                            "label": row["instance_name"],
                            "value": _number(row[f"{component}_power_w"]),
                        }
                    )
    metadata_path = path.with_name("metadata.json")
    metadata = (
        read_json(metadata_path, optional_floats=True)
        if "lx" in columns and metadata_path.is_file()
        else {}
    )
    views = []
    for component, items in components.items():
        views.append(
            _view(
                f"Instance {component} power",
                "power",
                items,
                unit="W",
                summary={
                    "reported_instances": len(items),
                    "reported_sum_w": sum(item["value"] for item in items),
                    "quantity": "Power per instance; not power per area",
                    "component": component,
                    "spatial_coverage": metadata,
                },
            )
        )
    return views


def inventory(path):
    document = read_json(path, optional_floats=True)
    # RC and export summaries are result browsing, not fabricated geometric motion.
    return [_view(path.stem, "report", [], summary=document)]


def collect_analysis(
    step, directory: Path, started_unix_ns: int, *, use_display: bool = True, workspace_dir=None
) -> dict:
    step_kind = inserted_step_kind(step.name) or step.name
    from chipcompiler.tools.geometry_display import belongs_to_step, display_manifest, metadata

    unavailable = []
    manifest = display_manifest(step)
    lines = []
    if use_display and manifest:
        manifest = Path(manifest)
        try:
            source = current_artifact(manifest, started_unix_ns, workspace_dir=workspace_dir)
            if source is not None:
                lines = source.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            unavailable.append(f"{manifest}: {error}")
    if lines and manifest is not None:
        native_views = 0
        for line in lines:
            if not line.startswith("display."):
                continue
            try:
                _, value = line.split("=", 1)
                asset = within(manifest.parent, manifest.parent / value.strip())
                info = metadata(asset)
                kind = info["kind"]
            except (OSError, ValueError, KeyError) as error:
                unavailable.append(f"{line}: {error}")
                logger.warning("Invalid Replay display asset %s: %s", line, error)
                continue
            if not belongs_to_step(step.name, kind):
                continue
            if kind in {"power", "timing", "lvs", "antenna", "em", "rcx", "drc"} or (
                kind == "ir" and not info.get("layer")
            ):
                native_views += 1
        if step_kind == StepEnum.DRC:
            native_views += int(
                any(line.startswith("drc=") and line.endswith(".gdisplay") for line in lines)
            )
        if native_views:
            relative = "subflows/analysis/overlays/index.json"
            atomic_json(
                directory / relative,
                {
                    "schema": "ecos.replay.analysis.v2",
                    "views": [],
                    "unavailable": unavailable,
                    "geometry_display": True,
                },
            )
            return {"analysis": relative, "analysis_view_count": native_views}
    root = Path(step.directory).resolve() if getattr(step, "directory", None) else None
    emir_pattern = "data/emir/emir_reporter/ir_drop.json"
    if step_kind == StepEnum.EMIR and (directory / "capture/analysis/emir.json").is_file():
        root = (directory / "capture/analysis").resolve()
        emir_pattern = "emir.json"
    if root is None:
        return {}

    def candidate(resolve):
        return resolve(root).relative_to(root).as_posix()

    patterns = {
        StepEnum.DRC: [(candidate(resolve_drc_violations), lambda p: violations(p, "drc"))],
        StepEnum.LVS: [(candidate(resolve_lvs_detail), lambda p: violations(p, "lvs"))],
        StepEnum.ANTENNA_CHECK: [
            (name, lambda p: violations(p, "antenna"))
            for name in (*ANTENNA_VIOLATIONS, "feature/*.step.json")
        ],
        StepEnum.STA: [("feature/**/timing_paths.json", timing)],
        StepEnum.POWER_ANALYSIS: [
            ("output/geometry/power/instance_power_geometry.tsv", power),
            (candidate(resolve_power_dataset), power),
        ],
        StepEnum.RCX: [("output/*.spef*", rcx)],
        StepEnum.LEC: [("output/*_result.json", formal)],
        SkippableStepEnum.POST_ROUTE_LEC: [("output/*_result.json", formal)],
        StepEnum.HARDEN: [
            ("output/*.lef", lambda p: lef_views(p, Path(step.input.def_))),
            ("output/*.lib", liberty_views),
        ],
        StepEnum.EMIR: [(emir_pattern, lambda p: read_json(p)["views"])],
    }
    if step_kind not in patterns:
        return {}
    relative = "subflows/analysis/overlays"
    destination = directory / relative
    views = []
    if step_kind == StepEnum.HARDEN:
        try:
            views.append(deliverables(step, started_unix_ns, workspace_dir or root, unavailable))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            unavailable.append(f"Harden deliverables: {error}")
    single_source = step_kind in {StepEnum.POWER_ANALYSIS, StepEnum.ANTENNA_CHECK}
    parsed_source = False
    for pattern, parse in patterns[step_kind]:
        if parse is rcx:
            from chipcompiler.tools.ecc.spef_io import published_spefs

            try:
                paths = published_spefs(root / "output")
            except ValueError as error:
                unavailable.append(str(error))
                break
        else:
            paths = sorted(root.glob(pattern))
        fresh = False
        parsed_source = False
        for path in paths:
            try:
                if not path.is_file() or path.stat().st_mtime_ns < started_unix_ns:
                    continue
                fresh = True
                source = within(root, path)
                if workspace_dir is not None:
                    within(Path(workspace_dir), source)
                if parse is power:
                    raw_hash = hashlib.sha256()
                    parsed = power(source, digest=raw_hash)
                    digest = raw_hash.hexdigest()
                else:
                    parsed = parse(source)
                    with source.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if not isinstance(parsed, list) or any(
                    not isinstance(view, dict) or "kind" not in view or "items" not in view
                    for view in parsed
                ):
                    raise ValueError("Invalid Replay analysis views")
                for view in parsed:
                    view["source"] = {
                        "report": source.relative_to(root).as_posix(),
                        "sha256": digest,
                    }
                    view["basis"] = "final"
                parsed_source = True
                views.extend(parsed)
                if single_source:
                    break
            except (
                OSError,
                EOFError,
                zlib.error,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as error:
                unavailable.append(f"{path.relative_to(root)}: {error}")
                logger.warning("Replay analysis unavailable: %s", unavailable[-1])
        if single_source and parsed_source:
            break
        if not fresh and step_kind != StepEnum.RCX and not single_source:
            unavailable.append(f"No current report: {pattern}")
    if single_source and not parsed_source:
        unavailable.append(f"No current report: {step_kind}")
    if step_kind in {StepEnum.LEC, SkippableStepEnum.POST_ROUTE_LEC}:
        for path in sorted((directory / "capture").glob("kepler-*.json")):
            try:
                event = read_json(path, optional_floats=True)
                if not isinstance(event, dict) or not isinstance(event.get("metrics", {}), dict):
                    raise ValueError("Invalid Kepler Replay event")
                if event.get("state_domain") == "analysis_complete":
                    views.append(
                        {
                            "label": "Formal coverage",
                            "kind": "formal",
                            "basis": "final",
                            "items": [],
                            "summary": event.get("metrics", {}),
                        }
                    )
                elif event.get("phase") in {
                    "cec_difference_cone",
                    "sec_difference_cone",
                    "sec_counterexample",
                }:
                    metrics = event.get("metrics", {})
                    views.append(
                        {
                            "label": event["phase"].replace("_", " "),
                            "kind": "formal",
                            "basis": "final",
                            "items": [
                                {"label": key.replace("_", " "), "details": value}
                                for key, value in metrics.items()
                            ],
                            "summary": {
                                "source_phase": event["phase"],
                                "coordinate_space": "logical",
                                "note": (
                                    "Engine witness/cone evidence; no inferred physical mapping"
                                ),
                            },
                        }
                    )
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                unavailable.append(f"{path.name}: {error}")
    payload = compact_analysis(views, unavailable)
    atomic_json(destination / "index.json", sanitize_floats(payload))
    return {"analysis": f"{relative}/index.json", "analysis_view_count": len(views)}
