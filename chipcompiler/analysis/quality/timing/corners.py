"""Read configured STA scenarios and aggregate independent extrema, never preview totals."""

import re
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.qor.sta import _nonnegative_int
from chipcompiler.analysis.qor.summary_contract import summary_gates
from chipcompiler.analysis.quality.reader import Workspace, quantity
from chipcompiler.data.artifacts.names import QOR_SUMMARY_PATH, STA_QOR_SUMMARY_FILENAME
from chipcompiler.utility.json import JsonObject

# Payload and I/O limits, independent of any design, PDK or signoff policy.
MAX_CORNERS = 64
MAX_SUMMARY_BYTES = 256 * 1024
CHECKS = ("setup", "hold")
DRV = {"transition": "tran", "capacitance": "cap", "fanout": "fanout"}


def count(value: object) -> int | None:
    """Only losslessly serializable counts may cross the browser boundary."""
    return quantity(_nonnegative_int(value))


def nanoseconds(obj: JsonObject) -> bool:
    """The existing STA contract specifies ns implicitly or explicitly."""
    return obj.get("time_unit", "ns") == "ns" and obj.get("unit", "ns") == "ns"


def _name(value: object) -> bool:
    # A scenario comes from ECC's <STA-corner>/<RC-corner> contract, never a path
    # supplied in a summary_file field. No directory traversal or local paths.
    return (
        isinstance(value, str)
        and len(value) <= 256
        and bool(re.fullmatch(r"[\w.-]+/[\w.-]+", value))
        and all(part.strip(".") for part in value.split("/"))
    )


def _row(name: str, raw: JsonObject) -> dict:
    result: dict[str, float | str | None] = {"corner": name}
    summary = raw.get_obj("summary")
    for side in CHECKS:
        group = summary.get_obj(side)
        if not nanoseconds(group):
            group = JsonObject()
        result[side + "WnsNs"] = group.get_number("wns")
        result[side + "TnsNs"] = group.get_number("tns")
        result[side + "Nvp"] = count(group.get("nvp"))
    stats = raw.get_obj("design_statistics")
    for key, field_name in DRV.items():
        result[key] = count(stats.get(field_name))
    result["tdrc"] = count(stats.get("tdrc"))
    return result


def _invalid(row: dict) -> bool:
    return any(row[side + key] is None for side in CHECKS for key in ("WnsNs", "TnsNs", "Nvp"))


def _contradicts(row: dict) -> bool:
    for side in CHECKS:
        wns, tns, nvp = (row[side + key] for key in ("WnsNs", "TnsNs", "Nvp"))
        # A violation can round to signed zero in either slack field.
        if (nvp == 0 and (wns < 0 or tns < 0)) or (nvp > 0 and wns > 0):
            return True
    return False


@dataclass
class Corners:
    expected: int | None = None
    names: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)
    truncated: bool = False
    conflict: bool = False

    @property
    def loaded(self) -> int:
        return len(self.names) - len(self.missing) - len(self.invalid)

    @property
    def complete(self) -> bool:
        return (
            self.loaded > 0
            and self.expected == self.loaded == len(self.names)
            and not self.truncated
        )

    def coverage(self) -> dict:
        return {
            "expected": self.expected,
            "loaded": self.loaded,
            "missing": self.missing,
            "invalid": self.invalid,
            "truncated": self.truncated,
        }

    def _total(self, key: str) -> int | None:
        if not self.complete or any(row[key] is None for row in self.rows):
            return None
        return count(sum(row[key] for row in self.rows))

    def counts_available(self) -> bool:
        keys = (*DRV, *(side + "Nvp" for side in CHECKS))
        return all(self._total(key) is not None for key in keys)

    def check(self, side: str) -> dict:
        result = {"nvp": self._total(side + "Nvp")}
        for metric in ("wns", "tns"):
            key = side + metric.capitalize() + "Ns"
            measured = (row for row in self.rows if row[key] is not None)
            worst = min(measured, key=lambda row: row[key], default={})
            result[metric + "Ns"] = worst.get(key)
            result[metric + "Corner"] = worst.get("corner")
        return result

    def drv(self) -> dict:
        reported = (row for row in self.rows if row["tdrc"] is not None)
        worst = max(reported, key=lambda row: row["tdrc"], default={})
        return {
            **{key: self._total(key) for key in DRV},
            "worstTdrc": worst.get("tdrc"),
            "worstCorner": worst.get("corner"),
        }

    def _metric_values(self) -> dict:
        values = {
            "sta_corner_count": self.loaded,
            "sta_expected_corner_count": self.expected,
            "sta_missing_corner_count": len(self.missing),
        }
        for side in CHECKS:
            check = self.check(side)
            values[f"sta_{side}_wns"] = check["wnsNs"]
            values[f"sta_{side}_tns"] = check["tnsNs"]
            values[f"sta_{side}_violation_count"] = check["nvp"]
        drv = self.drv()
        for kind in DRV:
            values[f"sta_max_{kind}_violation_count"] = drv[kind]
        return values

    def _signoff_conflict(self, signoff: JsonObject, values: dict) -> bool:
        coverage = signoff.get_obj("coverage")
        if coverage.get("status", "pass") != "pass":
            return True
        if count(coverage.get("available_count", self.loaded)) != self.loaded:
            return True
        for side in CHECKS:
            recorded = signoff.get_obj(side)
            nvp = values[f"sta_{side}_violation_count"]
            if "violation_count" in recorded and count(recorded["violation_count"]) != nvp:
                return True
            if recorded.get_str("status") == "pass" and nvp:
                return True
            for metric in ("wns", "tns"):
                value = values[f"sta_{side}_{metric}"]
                key = f"worst_{metric}_ns"
                if key in recorded and recorded.get_number(key) != value:
                    return True
                corner = recorded.get(f"worst_{metric}_corner")
                if corner is not None and not any(
                    row["corner"] == corner and row[side + metric.capitalize() + "Ns"] == value
                    for row in self.rows
                ):
                    return True
        drv = signoff.get_obj("drv")
        for kind in DRV:
            key = f"max_{kind}_violation_count"
            total = values["sta_" + key]
            if total is not None and key in drv and count(drv[key]) != total:
                return True
            if drv.get_str("status") == "pass" and total:
                return True
        return False

    def conflict_source(
        self, sta: JsonObject, metrics: JsonObject, gates: list[dict]
    ) -> str | None:
        """Cross-check independent count, corner, signoff and metric projections."""
        if self.expected is not None and self.expected < len(self.names):
            return "sta.step"
        if not self.complete:
            return None
        values = self._metric_values()
        for name, value in values.items():
            if value is None:
                continue
            key = name if name.startswith("sta_max_") else name.removeprefix("sta_")
            if key in sta and sta.get_number(key) != value:
                return "sta.step"
        if self._signoff_conflict(sta.get_obj("signoff_metrics"), values):
            return "sta.step"
        for gate in gates:
            for item in JsonObject(gate).get_list("metrics"):
                observation = JsonObject(item)
                key = observation.get_str("id")
                if (
                    values.get(key) is not None
                    and observation.get("actual") is not None
                    and (
                        observation.get_number("actual") != values[key]
                        or observation.get("unit", METRIC_REGISTRY[key][0])
                        != METRIC_REGISTRY[key][0]
                    )
                ):
                    return "qor_summary"
        for raw in metrics.get_list("metrics"):
            metric = JsonObject(raw)
            key = metric.get_str("id")
            if values.get(key) is not None and (
                metric.get_str("unit") != METRIC_REGISTRY[key][0]
                or metric.get_number("value") != values[key]
            ):
                return "qor_metrics"
        return None


def read_corners(ws: Workspace, feature: Path, sta: JsonObject, metrics: JsonObject) -> Corners:
    signoff = sta.get_obj("signoff_metrics")
    coverage = signoff.get_obj("coverage")
    expected = count(coverage.get("expected_count", sta.get("expected_corner_count")))
    records = signoff.get_list("corners")
    names = (
        [JsonObject(record).get_str("sta_corner") for record in records]
        if records
        else [*sta.get_list("loaded_corners"), *sta.get_list("missing_corners")]
    )
    corners = Corners(expected=expected, truncated=len(names) > MAX_CORNERS)
    if signoff and (
        type(signoff.get("schema_version")) is not int or signoff["schema_version"] != 1
    ):
        ws.issue("sta_schema_unsupported", "sta.step", "sta")
        return corners

    for name in names[:MAX_CORNERS]:
        if not _name(name) or name in corners.names:
            corners.conflict = True
            continue
        corners.names.append(name)
        path = feature / name / STA_QOR_SUMMARY_FILENAME
        raw = ws.read_json(path, limit=MAX_SUMMARY_BYTES)
        if raw is None:
            if path in ws.files(path.parent):
                corners.invalid.append(name)
            else:
                corners.missing.append(name)
            continue
        obj = JsonObject(raw)
        if (
            obj.get("corner", name) != name
            or not nanoseconds(obj)
            or not nanoseconds(obj.get_obj("summary"))
            or type(obj.get("schema_version", 1)) is not int
            or obj.get("schema_version", 1) != 1
        ):
            corners.invalid.append(name)
            continue
        row = _row(name, obj)
        if _invalid(row):
            corners.invalid.append(name)
        elif _contradicts(row):
            corners.conflict = True
        corners.rows.append(row)

    if not corners.complete:
        ws.issue("sta_coverage_incomplete", "sta.step", "sta")
    if corners.conflict:
        ws.issue("sta_corner_conflict", "sta.step", "sta")
    gates = summary_gates(ws.read_json(feature.parent / QOR_SUMMARY_PATH, limit=MAX_SUMMARY_BYTES))
    if source := corners.conflict_source(sta, metrics, gates):
        corners.conflict = True
        ws.issue("sta_metric_conflict", source, "sta")
    return corners
