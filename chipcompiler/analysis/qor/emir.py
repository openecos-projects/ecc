"""Extract advisory power-grid facts from the native EMIR reports."""

import csv
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from chipcompiler.data import StateEnum, StepEnum
from chipcompiler.data.step import StepDirectories
from chipcompiler.utility.json import JsonObject, finite_number, json_read_object
from chipcompiler.utility.path import path_is_within


@dataclass(frozen=True)
class EmirFacts:
    # NOTE: fields named *_pct store fractions in [0, 1], not percentages in [0, 100].
    # The _pct suffix is retained for backward compatibility with Schema v3 and
    # existing consumers. Consider renaming in a future major version.
    max_ir_drop_pct: float | None = None
    vdd_worst_drop_pct: float | None = None
    vss_worst_bounce_pct: float | None = None
    ir_source_path: str | None = None
    em_violations: int | None = None
    em_evaluated: int | None = None
    em_applicable: int | None = None
    em_coverage_percent: float | None = None
    em_source_path: str | None = None


def _samples(path: Path) -> Iterator[tuple[float, float]]:
    if path.suffix == ".json":
        data = json_read_object(path)
        views = data.get("views")
        if data.get("schema") != "ecos.emir.ir.v1" or not isinstance(views, list):
            return
        for view in views:
            items = JsonObject(view).get("items")
            if isinstance(items, list):
                for item in items:
                    details = JsonObject(item).get_obj("details")
                    v, ideal = (
                        finite_number(details.get(k)) for k in ("voltage_v", "ideal_voltage_v")
                    )
                    if v is not None and ideal is not None:
                        yield v, ideal
        return
    with path.open() as stream:
        for line in stream:
            fields = line.split()
            if len(fields) < 4:
                continue
            try:
                v, ideal = float(fields[0]), float(fields[1])
            except ValueError:
                continue
            if finite_number(v) is not None and finite_number(ideal) is not None:
                yield v, ideal


def _ir_facts(root: Path, path: Path) -> EmirFacts:
    if not path_is_within(path, root) or not path.is_file():
        return EmirFacts()
    drop = bounce_v = nominal = None
    try:
        for index, (voltage, ideal) in enumerate(_samples(path), start=1):
            if ideal > 0:
                # Use the lowest measured supply to normalize ground bounce on multi-rail designs.
                nominal = min(nominal, ideal) if nominal is not None else ideal
                drop = max(drop or 0.0, min(1.0, (ideal - voltage) / ideal))
            elif ideal == 0:
                bounce_v = max(bounce_v or 0.0, abs(voltage))
            # Native text is worst-first. Keep looking past the normal scan
            # limit if the other rail has not appeared yet. JSON is unsorted.
            if (
                index >= 50_000
                and path.suffix != ".json"
                and drop is not None
                and bounce_v is not None
            ):
                break
    except (ValueError, OSError):
        return EmirFacts()
    bounce = min(1.0, bounce_v / nominal) if bounce_v is not None and nominal else None
    # Discard subtraction roundoff at advisory boundaries (e.g. 1.0 - 0.95).
    drop = round(drop, 15) if drop is not None else None
    worst = max((x for x in (drop, bounce) if x is not None), default=None)
    return EmirFacts(
        worst, drop, bounce, path.relative_to(root).as_posix() if worst is not None else None
    )


def read_emir_report(root: Path, report: Path) -> EmirFacts:
    if not path_is_within(report, root):
        return EmirFacts()
    paths = sorted(report.glob("*.ir.worst"))
    if not paths:
        paths = [report / "ir.rpt"] if (report / "ir.rpt").is_file() else [report / "ir_drop.json"]
    candidates = [_ir_facts(root, path) for path in paths]
    ir = max(
        candidates,
        key=lambda facts: facts.max_ir_drop_pct if facts.max_ir_drop_pct is not None else -1,
    )
    ir = replace(
        ir,
        vdd_worst_drop_pct=max(
            (f.vdd_worst_drop_pct for f in candidates if f.vdd_worst_drop_pct is not None),
            default=None,
        ),
        vss_worst_bounce_pct=max(
            (f.vss_worst_bounce_pct for f in candidates if f.vss_worst_bounce_pct is not None),
            default=None,
        ),
    )
    path = report / "em_summary.csv"
    if path_is_within(path, root):
        try:
            with path.open(newline="") as stream:
                row = next(csv.DictReader(stream), {})
            violations, evaluated, applicable = (
                int(row[k]) for k in ("violations", "evaluated", "applicable")
            )
            coverage = float(row["coverage_percent"])
            if min(violations, evaluated, applicable) >= 0 and 0 <= coverage <= 100:
                return replace(
                    ir,
                    em_violations=violations,
                    em_evaluated=evaluated,
                    em_applicable=applicable,
                    em_coverage_percent=coverage,
                    em_source_path=path.relative_to(root).as_posix(),
                )
        except (ValueError, KeyError, TypeError, OSError, csv.Error):
            pass
    return ir


def read_emir_facts(
    workspace_root: Path, directories: StepDirectories, flow_states: Mapping[str, str]
) -> EmirFacts | None:
    if flow_states.get(StepEnum.EMIR.value) != StateEnum.Success.value:
        return None
    return read_emir_report(workspace_root, directories.path(StepEnum.EMIR.value) / "report")
