"""Persistent artifacts in preference order, including legacy workspaces."""

from pathlib import Path


def _resolve(root: Path, *names: str) -> Path:
    return next((root / name for name in names if (root / name).is_file()), root / names[-1])


def resolve_power_ploc(pdn_dir: Path, configured_path: str | Path | None = None) -> Path:
    if configured_path:
        return Path(configured_path)
    return _resolve(pdn_dir, "output/power.ploc", "data/fp/pdn_generator/power.ploc")


def resolve_instance_power(power_dir: Path, *, accepted_path: Path | None = None) -> Path:
    return accepted_path or _resolve(
        power_dir,
        "output/instance_power.tsv.gz",
        "output/instance_power.tsv",
        "data/pw/power_reporter/instance_power.tsv",
    )


def resolve_antenna_repair_step(filler_dir: Path) -> Path:
    return _resolve(
        filler_dir,
        "feature/antenna_repair.step.json",
        "data/mj/antenna_repairer/antenna_repair.step.json",
    )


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
