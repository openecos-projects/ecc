"""Names and relative paths of structured reports and geometry snapshots."""

from pathlib import Path

SUBFLOW_FILENAME = "subflow.json"

# The native viewer, replay and layout edits use the same output-relative path.
GEOMETRY_MANIFEST_FILENAME = "geometry.manifest"
GEOMETRY_MANIFEST_PATH = Path("geometry") / GEOMETRY_MANIFEST_FILENAME

# ecc-tools splits each corner's setup report by path type
# (in2out/in2reg/reg2out/reg2reg); hold (timing_min_*) reports stay optional.
STA_SUMMARY_STEM = "qor_summary"
STA_QOR_REPORT_FILENAME = f"{STA_SUMMARY_STEM}.rpt"
_STA_PATH_TYPES = ("in2out", "in2reg", "reg2out", "reg2reg")
STA_MAX_REPORT_FILENAMES = tuple(f"timing_max_{kind}.rpt" for kind in _STA_PATH_TYPES)
STA_MIN_REPORT_FILENAMES = tuple(f"timing_min_{kind}.rpt" for kind in _STA_PATH_TYPES)
STA_REPORT_FILENAMES = (STA_QOR_REPORT_FILENAME, *STA_MAX_REPORT_FILENAMES)
QOR_SUMMARY_FILENAME = f"{STA_SUMMARY_STEM}.json"
# Relative to the step directory, independently of the tool or flow preset.
QOR_SUMMARY_PATH = Path("analysis") / QOR_SUMMARY_FILENAME
QOR_METRICS_PATH = Path("analysis/qor_metrics.json")
STA_QOR_SUMMARY_FILENAME = QOR_SUMMARY_FILENAME
STA_TIMING_PATHS_FILENAME = "timing_paths.json"
# iPW writes power.rpt from the separate power_analysis step, so it is not an
# STA report artifact.
STA_POWER_REPORT_FILENAME = "power.rpt"
STA_POWER_SUMMARY_FILENAME = "power_summary.json"
POST_SYNTHESIS_STA_CORNER = "post_synthesis"


# Identify the explicit test fixture and historical workspace copies.
SYNTHETIC_TECHNOLOGY_NAME = "ics55_synthetic.tech"


def technology_is_synthetic(technology_file: str | Path | None) -> bool:
    """Recognize synthetic test data in current and historical evidence."""
    if not technology_file:
        return False
    return Path(technology_file).name == SYNTHETIC_TECHNOLOGY_NAME


def temperature_token(temperature) -> str:
    try:
        numeric = float(temperature)
        if numeric.is_integer():
            temperature = int(numeric)
    except (TypeError, ValueError):
        pass
    return str(temperature).replace("-", "m").replace(".", "p")


def _resolve(root: Path, *names: str) -> Path:
    return next((root / name for name in names if (root / name).is_file()), root / names[-1])


def output_verilog_path(directory: Path, design: str, step: str) -> Path:
    """Default output netlist shared by physical steps and synthesis."""
    return directory / "output" / f"{design}_{step}.v.gz"
