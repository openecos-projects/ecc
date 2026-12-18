"""Publication policy for iEMIR's native report artifacts."""

import csv
import hashlib
import json
from collections.abc import Iterator
from heapq import nlargest
from math import isfinite
from pathlib import Path
from typing import Literal, TypedDict

from chipcompiler.tools.geometry_display import display_manifest
from chipcompiler.utility.compressed_io import move_file_atomic

EMIR_REPORTER_DIRECTORY = "emir_reporter"


def discard_ir_snapshot(data_dir: str | Path, geometry_manifest: str | Path | None) -> None:
    """Remove derived IR results before a rerun, including failed attempts."""
    if geometry_manifest is not None:
        root = Path(geometry_manifest).parent / "ir"
        for name in ("ir_drop.json", ".ir_drop.json.tmp"):
            (root / name).unlink(missing_ok=True)
    reporter = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    for pattern in ("ir_drop.json", "*.ir.worst", "ir-*.gdisplay", "em-*.gdisplay", "*.tmp"):
        for path in reporter.glob(pattern):
            path.unlink(missing_ok=True)


def publish_ir_snapshot(
    data_dir: str | Path, geometry_manifest: str | Path, *, fallback_dir: str | Path | None = None
) -> None:
    """Bind native structured IR samples to the just-saved geometry snapshot."""
    reporter = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    if any(reporter.glob("*.gdisplay")):
        return  # Native binary assets are bound by the shared geometry publisher.
    source = reporter / "ir_drop.json"
    if not source.is_file() and fallback_dir is not None:
        candidate = Path(fallback_dir) / "ir_drop.json"
        if candidate.is_file():
            source = candidate
    if not source.is_file():
        return  # Older ecc-tools runtimes still publish their textual reports.
    manifest = Path(geometry_manifest)
    if not manifest.is_file():
        raise FileNotFoundError(f"EMIR geometry snapshot is missing: {manifest}")
    document = json.loads(source.read_text())
    fields = dict(line.split("=", 1) for line in manifest.read_text().splitlines() if "=" in line)
    if (
        document.get("schema") != "ecos.emir.ir.v1"
        or document.get("coordinate_unit") != "dbu"
        or document.get("dbu_per_micron") != int(fields["dbu_per_micron"])
    ):
        raise ValueError("IR spatial data and geometry have incompatible units")
    document["geometry_manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
    target = manifest.parent / "ir" / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(document, separators=(",", ":"), allow_nan=False))
    temporary.replace(target)


def refresh_ir_snapshot(step) -> None:
    """Rebind legacy IR when another reporter updated the shared geometry manifest."""
    manifest = display_manifest(step)
    if manifest and (Path(manifest).parent / "ir/ir_drop.json").is_file():
        publish_ir_snapshot(
            step.data.steps["emir"],
            manifest,
            fallback_dir=getattr(getattr(step, "report", None), "dir", None),
        )


def publish_emir_reports(data_dir: str | Path, report_dir: str | Path) -> None:
    """Move native iEMIR reports into report_dir without duplicating large blobs."""
    reporter_dir = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    report_root = Path(report_dir)
    if report_root.resolve() == reporter_dir.resolve():
        raise ValueError("EMIR publication requires distinct data and report directories")
    # A missing source or an interrupted move must not expose a prior measurement.
    for pattern in (
        "ir.rpt",
        "em.rpt",
        "em_summary.csv",
        "supply_coverage.rpt",
        "ir_windows.tsv",
        "ir_drop.json",
        "*.ir.worst",
    ):
        for stale in report_root.glob(pattern):
            stale.unlink(missing_ok=True)
    if not reporter_dir.is_dir():
        raise FileNotFoundError(f"iEMIR report directory does not exist: {reporter_dir}")

    report_paths = sorted(path for path in reporter_dir.rglob("*") if path.is_file())
    if not report_paths:
        raise FileNotFoundError(f"iEMIR did not produce any reports in {reporter_dir}")

    has_binary_display = any(path.suffix == ".gdisplay" for path in report_paths)
    for source_path in report_paths:
        if source_path.suffix in {".gdisplay", ".tmp"}:
            continue
        if has_binary_display and source_path.name == "ir_drop.json":
            continue
        target_path = report_root / source_path.relative_to(reporter_dir)
        move_file_atomic(source_path, target_path)


class IrHotspot(TypedDict):
    voltage_v: float
    ideal_voltage_v: float
    drop_mv: float
    drop_percent: float | None
    net: str
    x_um: float
    y_um: float
    layer: str


class EmHotspot(TypedDict):
    kind: Literal["wire", "via"]
    layer: str
    em_ratio_percent: float
    current_a: float
    net: str
    width_um: float | None
    x1_um: float
    y1_um: float
    x2_um: float | None
    y2_um: float | None


def _lines(path: Path) -> Iterator[str]:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            yield from stream
    except OSError:
        return


def _number(text: str) -> float:
    value = float(text)
    if not isfinite(value):
        raise ValueError("non-finite report value")
    return value


def _ir_hotspots(path: Path) -> tuple[list[IrHotspot], list[IrHotspot], float | None]:
    # Track each net before selecting a bounded global sample. A rail's
    # worst node need not be in the global top 20.
    rails: dict[str, IrHotspot] = {}
    nominal = None

    def rows() -> Iterator[IrHotspot]:
        nonlocal nominal
        for line in _lines(path):
            before, _, tail = line.partition("(")
            coords, end, layer = tail.partition(")")
            if not end or not layer.strip():
                continue
            try:
                voltage, ideal, net = before.split()
                v, ref = _number(voltage), _number(ideal)
                x, y = map(_number, coords.split(","))
            except ValueError:
                continue
            if ref > 0:
                nominal = min(nominal, ref) if nominal is not None else ref
            row = IrHotspot(
                voltage_v=v,
                ideal_voltage_v=ref,
                drop_mv=round(abs(ref - v) * 1000, 12),
                drop_percent=None,
                net=net,
                x_um=x,
                y_um=y,
                layer=layer.strip(),
            )

            if net not in rails or rails[net]["drop_mv"] < row["drop_mv"]:
                rails[net] = row
            yield row

    worst = nlargest(20, rows(), key=lambda row: row["drop_mv"])
    by_net = nlargest(32, rails.values(), key=lambda row: row["drop_mv"])
    for row in worst + by_net:
        # Match QoR's lowest positive supply for ground bounce on multi-rail designs.
        reference = abs(row["ideal_voltage_v"]) or nominal
        if reference:
            row["drop_percent"] = row["drop_mv"] / (10 * reference)
    return worst, by_net, nominal


def _em_rows(path: Path) -> Iterator[EmHotspot]:
    for line in _lines(path):
        before, _, tail = line.partition("(")
        coords, end, details = tail.partition(")")
        if not end or line.startswith("#"):
            continue
        layer = before.strip().removeprefix("via ").strip()
        try:
            ratio, current, net, *dimensions = details.split()
            if not ratio.endswith("%"):
                continue
            points = list(map(_number, coords.replace(",", " ").split()))
            if len(points) == 2:
                x1, y1 = points
                width = x2 = y2 = None
            else:
                x1, y1, x2, y2 = points
                width = _number(dimensions[0]) if dimensions else None
            yield EmHotspot(
                kind="via" if x2 is None else "wire",
                layer=layer,
                em_ratio_percent=_number(ratio[:-1]),
                current_a=_number(current),
                net=net,
                width_um=width,
                x1_um=x1,
                y1_um=y1,
                x2_um=x2,
                y2_um=y2,
            )
        except ValueError:
            continue


def _em_summary(path: Path) -> dict[str, int | float]:
    try:
        row = next(csv.DictReader(_lines(path)), {})
    except csv.Error:
        return {}
    summary: dict[str, int | float] = {}
    for key in (
        "applicable",
        "evaluated",
        "no_rule",
        "invalid_input",
        "excluded",
        "violations",
        "coverage_percent",
        "threshold_percent",
    ):
        if value := row.get(key):
            try:
                summary[key] = _number(value) if key.endswith("_percent") else int(value)
            except ValueError:
                continue
    return summary


class SupplyCoverage(TypedDict):
    allow_unmapped_pg_pins: bool
    total_explicit_supply_power_w: float | None
    power_side_analyzed_w: float | None
    incomplete_supply_power_w: float | None
    coverage_percent: float | None
    unmapped_power_current_a: float | None
    unmapped_ground_current_a: float | None
    supplies_without_both_contacts: int | None


def _supply_coverage(path: Path, *, allow_unmapped: bool) -> SupplyCoverage:
    values: dict[str, str] = {}
    for line in _lines(path):
        fields = line.split()
        if len(fields) == 2:
            values[fields[0]] = fields[1]

    def measure(name: str) -> float | None:
        try:
            return _number(values[name])
        except (ValueError, KeyError):
            return None

    total = measure("total_explicit_supply_power_w")
    analyzed = measure("power_side_analyzed_w")
    missing = measure("supplies_without_both_contacts")
    return {
        "allow_unmapped_pg_pins": allow_unmapped or values.get("allow_unmapped_pg_pins") == "1",
        "total_explicit_supply_power_w": total,
        "power_side_analyzed_w": analyzed,
        "incomplete_supply_power_w": measure("incomplete_supply_power_w"),
        "coverage_percent": 100 * analyzed / total
        if total is not None and total > 0 and analyzed is not None
        else None,
        "unmapped_power_current_a": measure("unmapped_power_current_a"),
        "unmapped_ground_current_a": measure("unmapped_ground_current_a"),
        "supplies_without_both_contacts": int(missing)
        if missing is not None and missing.is_integer()
        else None,
    }


def _exploratory_header(path: Path) -> bool:
    for line in _lines(path):
        if not line.startswith("#"):
            break
        if "EXPLORATORY" in line:
            return True
    return False


class EmirFeatureSummary(TypedDict):
    technology_is_synthetic: bool
    exploratory: bool
    supply_coverage: SupplyCoverage
    em_summary: dict[str, int | float]
    top_ir_hotspots: list[IrHotspot]
    ir_worst_nets: list[IrHotspot]
    ground_reference_v: float | None
    top_em_hotspots: list[EmHotspot]


def emir_feature_summary(
    report_dir: Path, *, technology_is_synthetic: bool, allow_unmapped_pg_pins: bool
) -> EmirFeatureSummary:
    """Read published reports, bounding hotspot memory even for full native dumps."""
    ir, em = report_dir / "ir.rpt", report_dir / "em.rpt"
    worst, by_net, nominal = _ir_hotspots(ir)
    supply = _supply_coverage(
        report_dir / "supply_coverage.rpt", allow_unmapped=allow_unmapped_pg_pins
    )
    return {
        "technology_is_synthetic": technology_is_synthetic,
        "exploratory": supply["allow_unmapped_pg_pins"]
        or _exploratory_header(ir)
        or _exploratory_header(em),
        "supply_coverage": supply,
        "em_summary": _em_summary(report_dir / "em_summary.csv"),
        "top_ir_hotspots": worst,
        "ir_worst_nets": by_net,
        "ground_reference_v": nominal,
        "top_em_hotspots": nlargest(20, _em_rows(em), key=lambda row: row["em_ratio_percent"]),
    }
