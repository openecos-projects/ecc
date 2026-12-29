"""Locate tool inputs using current and historical ECC paths."""

from pathlib import Path

from chipcompiler.data.artifacts.resolvers import (
    ANTENNA_VIOLATIONS,
    _resolve,
    resolve_antenna_violations,
    resolve_drc_violations,
    resolve_lvs_detail,
    resolve_power_dataset,
)

__all__ = [
    "resolve_antenna_repair_step",
    "resolve_power_ploc",
    "ANTENNA_VIOLATIONS",
    "_resolve",
    "resolve_antenna_violations",
    "resolve_drc_violations",
    "resolve_lvs_detail",
    "resolve_power_dataset",
]


def resolve_power_ploc(pdn_dir: Path, configured_path: str | Path | None = None) -> Path:
    if configured_path:
        return Path(configured_path)
    return _resolve(pdn_dir, "output/power.ploc", "data/fp/pdn_generator/power.ploc")


def resolve_antenna_repair_step(filler_dir: Path) -> Path:
    return _resolve(
        filler_dir,
        "feature/antenna_repair.step.json",
        "data/mj/antenna_repairer/antenna_repair.step.json",
    )
