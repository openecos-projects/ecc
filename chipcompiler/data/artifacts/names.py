"""Names of structured STA and power reports."""

from pathlib import Path

# ecc-tools splits each corner's setup report by path type
# (in2out/in2reg/reg2out/reg2reg); hold (timing_min_*) reports stay optional.
STA_SUMMARY_STEM = "qor_summary"
STA_QOR_REPORT_FILENAME = f"{STA_SUMMARY_STEM}.rpt"
STA_REPORT_FILENAMES = (
    STA_QOR_REPORT_FILENAME,
    "timing_max_in2out.rpt",
    "timing_max_in2reg.rpt",
    "timing_max_reg2out.rpt",
    "timing_max_reg2reg.rpt",
)
QOR_SUMMARY_FILENAME = f"{STA_SUMMARY_STEM}.json"
STA_QOR_SUMMARY_FILENAME = QOR_SUMMARY_FILENAME
STA_TIMING_PATHS_FILENAME = "timing_paths.json"
# iPW writes power.rpt from the separate power_analysis step, so it is not an
# STA report artifact.
STA_POWER_REPORT_FILENAME = "power.rpt"
STA_POWER_SUMMARY_FILENAME = "power_summary.json"
POST_SYNTHESIS_STA_CORNER = "post_synthesis"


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
