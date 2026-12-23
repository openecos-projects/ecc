from .common import config_param

LEGACY_SUPPLY_MESSAGE = (
    "emir.supply_ground_pins uses pin names. Remove it and set emir.supply_ground_nets "
    "using the power and return-ground net names verified in the DEF."
)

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
        "emir.io_rail_widths",
        "emir",
        ("io_rail_widths",),
        {},
        applies="emir",
        description=(
            "Opt-in straight IO rail model for pad supplies. Map nets to rail widths in microns. "
            "Requires dedicated PLOC pads and a verified merged Filler GDS. Analysis only."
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
