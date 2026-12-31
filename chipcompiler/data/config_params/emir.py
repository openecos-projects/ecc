from pathlib import Path

from ..artifacts.names import SYNTHETIC_TECHNOLOGY_NAME
from .common import config_param


def technology_file_problem(value: object, *, check_file: bool = True) -> str | None:
    """Validate the same EMIR input at preflight and immediately before native execution."""
    if not isinstance(value, str) or not value.strip():
        return "EMIR technology file is unset."
    path = Path(value)
    # Copied and forked workspaces can still point at the original workspace's copy.
    if path.parts[-2:] == ("config", SYNTHETIC_TECHNOLOGY_NAME):
        return "EMIR still points to the legacy workspace test file."
    if not path.is_absolute():
        return f"EMIR technology file requires an absolute path, got {value!r}."
    if check_file and not path.is_file():
        return f"EMIR technology file does not exist or is not a file at {value!r}."
    return None


SCHEMAS = (
    config_param(
        "emir.allow_unmapped_pg_pins",
        "emir",
        ("allow_unmapped_pg_pins",),
        default=False,
        applies="emir",
        description=(
            "Allow exploratory EMIR with PG pins missing graph contacts. "
            "Omitted currents are reported; results are not full-chip signoff."
        ),
    ),
    config_param(
        "emir.technology_file_path",
        "emir",
        ("technology_file_path",),
        "",
        applies="emir",
        description="Absolute path to the EMIR process technology file; required for analysis.",
    ),
    config_param(
        "emir.ploc_file_path",
        "emir",
        ("ploc_file_path",),
        "",
        applies="emir",
        description=(
            "Absolute path to an external PLOC supply-location file; "
            "empty uses the upstream post-floorplan output."
        ),
    ),
    config_param(
        "emir.supply_ground_nets",
        "emir",
        ("supply_ground_nets",),
        {},
        applies="emir",
        description=(
            'DEF power-net to return-ground-net mapping (e.g. {"VDD": "VSS", '
            '"VDDIO": "VSSIO"}), used only when Liberty omits the return ground pin. '
            "Confirm these net pairs against the chip power plan."
        ),
    ),
)
