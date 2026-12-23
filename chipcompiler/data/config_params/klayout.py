"""Options of the post-harden KLayout steps.

Each option is ``<step>.<option>`` and maps to ``parameters[<step>][<option>]``
(``maps_to={"<step>": "<option>"}``), where the step reads it through
:func:`chipcompiler.tools.klayout_tool.step_io.step_options`. The registry
type-checks the value, so the step never receives an unchecked option.
Each step adds its entries to :data:`SCHEMAS`, built with the helpers below.
"""

from .common import ParamSchema


def timeout_option(step: str) -> ParamSchema:
    """``<step>.timeout_s``: how long the step's KLayout run may take."""
    return ParamSchema(
        param=f"{step}.timeout_s",
        group=step,
        name="timeout_s",
        type="int",
        default=3600,
        applies=step,
        maps_to={step: "timeout_s"},
        range=(1, None),
        unit="s",
        description=f"Seconds the {step} KLayout run may take before it fails.",
        example="7200",
    )


def threads_option(step: str) -> ParamSchema:
    """``<step>.threads``: the threads the step's KLayout script may use."""
    return ParamSchema(
        param=f"{step}.threads",
        group=step,
        name="threads",
        type="int",
        default=1,
        applies=step,
        maps_to={step: "threads"},
        range=(1, None),
        description=f"Threads the {step} KLayout script may use.",
        example="4",
    )


def flag_option(step: str, name: str, *, default: bool, description: str) -> ParamSchema:
    """``<step>.<name>``: a boolean switch of the step."""
    return ParamSchema(
        param=f"{step}.{name}",
        group=step,
        name=name,
        type="bool",
        default=default,
        applies=step,
        maps_to={step: name},
        description=description,
        example=str(not default).lower(),
    )


SCHEMAS: tuple[ParamSchema, ...] = (
    timeout_option("gds_lvs"),
    ParamSchema(
        param="gds_lvs.mode",
        group="gds_lvs",
        name="mode",
        type="str",
        default="transistor",
        choices=("transistor", "blackbox"),
        applies="gds_lvs",
        maps_to={"gds_lvs": "mode"},
        description=(
            "transistor compares every library cell device by device; blackbox"
            " compares library cells by their pins only (abstract LVS) and checks"
            " the wiring between them."
        ),
        example="blackbox",
    ),
    flag_option(
        "gds_drc",
        "feol",
        default=True,
        description="Run the front-end-of-line rules of the GDS DRC deck.",
    ),
    flag_option(
        "gds_drc",
        "beol",
        default=True,
        description="Run the back-end-of-line rules of the GDS DRC deck.",
    ),
    flag_option(
        "gds_drc",
        "offgrid",
        default=True,
        description="Run the off-grid rules of the GDS DRC deck.",
    ),
    timeout_option("gds_drc"),
    timeout_option("gds_antenna"),
    timeout_option("dummy_fill"),
    threads_option("dummy_fill"),
    timeout_option("density_check"),
    threads_option("density_check"),
    ParamSchema(
        param="density_check.window_step",
        group="density_check",
        name="window_step",
        type="float",
        default=50.0,
        applies="density_check",
        maps_to={"density_check": "window_step"},
        range=(1e-6, None),
        unit="um",
        description=(
            "Step between density windows of the density deck; the default 50 um"
            " matches the foundry Calibre deck (WINDOW 100 STEP 50)."
        ),
        example="25.0",
    ),
    flag_option(
        "chip_finish",
        "force_sealring",
        default=False,
        description=(
            "Generate the seal ring even when the layout has no IO pad ring. Core and "
            "block-only runs otherwise pass the input GDS through unchanged."
        ),
    ),
)
