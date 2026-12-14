"""Shared ECC database (``db_ecc.json``) configuration parameters."""

from .common import WORKSPACE_WIDE, config_param

SCHEMAS = (
    config_param(
        "db.thread_number",
        "db",
        ("INPUT", "thread_number"),
        4,
        applies=WORKSPACE_WIDE,
        description="Parallel thread count for ECC DB Liberty and design loading.",
        range=(1, 256),
    ),
    config_param(
        "db.spef_path",
        "db",
        ("INPUT", "spef_path"),
        "",
        applies=WORKSPACE_WIDE,
        description="Optional external parasitic SPEF path loaded by ECC DB.",
    ),
    config_param(
        "db.vcd_path",
        "db",
        ("INPUT", "vcd_path"),
        "",
        applies=WORKSPACE_WIDE,
        description="Optional switching-activity VCD path loaded by ECC DB.",
    ),
)
