"""iPW dataset, report and analysis file locations."""

from pathlib import Path

from chipcompiler.data.artifacts.names import (
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    _resolve,
)
from chipcompiler.data.types import StepEnum


def resolve_power_dataset(power_dir: Path, *, accepted_path: Path | None = None) -> Path:
    return accepted_path or _resolve(
        power_dir,
        "output/power.tsv.gz",
        "output/power.tsv",
        "data/pw/power_reporter/power.tsv",
    )


def power_report_path(data_dir: str | Path) -> Path:
    """Return iPW's native power report below its configured data directory."""
    return Path(data_dir) / "power_reporter" / STA_POWER_REPORT_FILENAME


def power_summary_path(feature_dir: str | Path) -> Path:
    """Return ECC's machine-readable summary location for a power step."""
    return Path(feature_dir) / STA_POWER_SUMMARY_FILENAME


def power_step_path(feature_dir: str | Path) -> Path:
    """Return the merged machine-readable power step artifact."""
    return Path(feature_dir) / f"{StepEnum.POWER_ANALYSIS.value}.step.json"


def native_power_report_path(power_step_directory: str | Path) -> Path:
    """Return the native iPW report of a power_analysis step."""
    return power_report_path(Path(power_step_directory) / "data" / "pw")


def published_power_report_path(power_step_directory: str | Path) -> Path:
    """Return the report a power_analysis step publishes."""
    return Path(power_step_directory) / "report" / f"{StepEnum.POWER_ANALYSIS.value}.rpt"


def power_report_source_path(power_step_directory: str | Path) -> Path:
    """Return the published report, or the native report before publication."""
    published = published_power_report_path(power_step_directory)
    return published if published.is_file() else native_power_report_path(power_step_directory)


def step_power_summary_path(power_step_directory: str | Path) -> Path:
    """Return the ECC power summary of a power_analysis step."""
    return power_summary_path(Path(power_step_directory) / "feature")


def power_dataset_path(power_step_directory: str | Path) -> Path:
    """Return iPW's power dataset TSV consumed by iEMIR."""
    return resolve_power_dataset(Path(power_step_directory))
