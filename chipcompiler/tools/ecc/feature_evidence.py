"""Select measurements and their JSON pointers together for feature reports."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from chipcompiler.data import WorkspaceStep
from chipcompiler.tools.ecc.qor_gates import qor_number
from chipcompiler.utility import json_read


def local_feature(step: WorkspaceStep, path: Path | str | None) -> Path | None:
    """Accept only the current step's own feature files, including after symlink resolution."""
    if not step.directory or not path:
        return None
    try:
        root = Path(step.directory).resolve() / "feature"
        candidate = Path(path)
        if (
            candidate.is_relative_to(step.directory)
            and ".." not in candidate.relative_to(step.directory).parts
            and candidate.resolve().is_relative_to(root)
            and candidate.is_file()
        ):
            return candidate
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def feature_data(step: WorkspaceStep, path: Path | str | None) -> dict:
    candidate = local_feature(step, path)
    value = json_read(candidate) if candidate else None
    return value if isinstance(value, dict) else {}


def count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def buffer_commit_count(
    commit: Mapping[str, object],
    canonical_key: str,
    legacy_key: str,
    *,
    default: int | None = None,
) -> int | None:
    """Parse one nonnegative buffer commit count with strict canonical precedence."""
    if canonical_key in commit:
        return count(commit[canonical_key])
    if legacy_key in commit:
        return count(commit[legacy_key])
    return default


def is_clean_skipped_buffer_commit(commit: Mapping[str, object]) -> bool:
    """Return True iff a skipped buffer commit carries no failure, counts, or mutation."""
    if commit.get("status") != "skipped":
        return False
    if commit.get("ok") is False:
        return False
    if bool(commit.get("topology_mutated", False)):
        return False
    requested = buffer_commit_count(commit, "requested_action_count", "action_count", default=0)
    accepted = buffer_commit_count(commit, "accepted_action_count", "accepted_count", default=0)
    rejected = buffer_commit_count(commit, "rejected_action_count", "rejected_count", default=0)
    failed = buffer_commit_count(commit, "failed_action_count", "failed_count", default=0)
    return requested == 0 and accepted == 0 and rejected == 0 and failed == 0


def lvs_count(data: dict) -> tuple[int, str] | None:
    if isinstance(data.get("lvs"), dict) and "violation_count" not in data:
        nested = lvs_count(data["lvs"])
        return (nested[0], "/lvs" + nested[1]) if nested is not None else None
    if "violation_count" in data:
        explicit = count(data["violation_count"])
        return (explicit, "/violation_count") if explicit is not None else None
    entries = data.get("violations")
    if not isinstance(entries, list):
        return None
    if any(
        data.get(flag) for flag in ("truncated", "violations_truncated", "is_truncated", "sampled")
    ):
        return None
    if data.get("violations_complete", True) is not True:
        return None
    return len(entries), "/violations"


@dataclass(frozen=True)
class RouteIteration:
    index: int
    row: dict
    selection: str


def select_dr(route: dict) -> RouteIteration | None:
    """Keep the original index so the reported value can be checked directly."""
    rows = route.get("DR")
    if not isinstance(rows, list) or not rows:
        return None
    status = route.get("stage_measured")
    if "stage_measured" in route and (not isinstance(status, dict) or status.get("DR") is not True):
        return None
    if "committed_dr_iter" in route:
        target = count(route["committed_dr_iter"])
        if target is None:
            return None
        selection = "committed"
    else:
        if status is not None:
            return None
        numbers = [count(row.get("iter")) for row in rows if isinstance(row, dict)]
        if len(set(numbers)) != len(rows) or None in numbers:
            return None
        target = max(n for n in numbers if n is not None)
        selection = "legacy_max_iteration"
    matches = [
        RouteIteration(index, row, selection)
        for index, row in enumerate(rows)
        if isinstance(row, dict) and count(row.get("iter")) == target
    ]
    return matches[0] if len(matches) == 1 else None


def measured_la(route: dict) -> dict:
    la = route.get("LA")
    if not isinstance(la, dict):
        return {}
    status = route.get("stage_measured")
    if "stage_measured" in route:
        return la if isinstance(status, dict) and status.get("LA") is True else {}
    # Older routers serialized a default LA structure even when LA never ran.
    if not any(la.get(key) for key in ("routing_demand_map", "routing_overflow_map")) and not any(
        (qor_number(la.get(key)) or 0) > 0 for key in ("total_demand", "total_overflow")
    ):
        return {}
    return la


def wire_scale(wire: dict, design_dbu: float | None) -> float | None:
    unit = wire.get("unit", "dbu")
    if unit == "um":
        return 1.0
    if unit != "dbu":
        return None
    dbu = wire.get("dbu_per_micron", design_dbu)
    if not isinstance(dbu, (int, float)) or isinstance(dbu, bool) or not isfinite(dbu) or dbu <= 0:
        return None
    if not float(dbu).is_integer() or (design_dbu is not None and dbu != design_dbu):
        return None
    return 1 / dbu


DR_FIELDS = {
    "route_dr_total_violation_count": "total_violation_num",
    "route_dr_total_patch_count": "total_patch_num",
    "route_dr_total_wirelength": "total_wire_length",
    "route_dr_total_via_count": "total_via_num",
}
LA_FIELDS = {"route_la_total_overflow": "total_overflow", "route_la_total_demand": "total_demand"}


def route_values(route: dict) -> dict[str, tuple[int | float, str]]:
    values: dict[str, tuple[int | float, str]] = {}
    la = measured_la(route)
    for key, field in LA_FIELDS.items():
        number = qor_number(la.get(field))
        if number is not None and number >= 0:
            values[key] = number, f"/routing/LA/{field}"
    final = select_dr(route)
    if final is not None:
        for key, field in DR_FIELDS.items():
            raw = final.row.get(field)
            if field == "total_wire_length":
                number = qor_number(raw) if route.get("wirelength_unit", "um") == "um" else None
            else:
                number = count(raw)
            if number is not None and number >= 0:
                values[key] = number, f"/routing/DR/{final.index}/{field}"
    return values
