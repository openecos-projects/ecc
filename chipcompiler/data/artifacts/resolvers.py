"""Persistent artifacts in preference order, including legacy workspaces."""

from pathlib import Path

from chipcompiler.data.artifacts.names import _resolve as _resolve
from chipcompiler.data.artifacts.power import resolve_power_dataset as resolve_power_dataset


def resolve_lvs_detail(lvs_dir: Path) -> Path:
    return _resolve(
        lvs_dir,
        "feature/lvs_detail.json.gz",
        "feature/lvs_detail.json",
        "data/lvs/lvs_reporter/ilvs.json",
    )


def resolve_drc_violations(drc_dir: Path) -> Path:
    return _resolve(
        drc_dir,
        "feature/drc_violations.json.gz",
        "feature/drc_violations.json",
        "data/drc/violation_map.json",
        "data/drc_final/violation_map.json",
    )


ANTENNA_VIOLATIONS = (
    "feature/antenna_violations.json.gz",
    "feature/antenna_violations.json",
    "data/mj/antenna_checker/antenna_violations.json",
)


def resolve_antenna_violations(ant_dir: Path) -> Path:
    return _resolve(ant_dir, *ANTENNA_VIOLATIONS)
