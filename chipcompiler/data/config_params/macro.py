from .common import ParamSchema

SCHEMAS = (
    ParamSchema(
        param="macro.engine",
        group="macro",
        name="engine",
        type="str",
        default="ifp",
        applies="macro_placement",
        choices=("ifp", "dreamplace"),
        maps_to={"macro": "engine"},
        description=(
            "Select the automatic macro placer. The default 'ifp' runs native C++ iFP "
            "analytical and DRC-aware placement on CPU without a GPU or DreamPlace. "
            "Use 'dreamplace' for DreamPlace macro placement."
        ),
        example="ifp",
    ),
    ParamSchema(
        param="macro.manual_placement",
        group="macro",
        name="manual_placement",
        type="bool",
        default=False,
        applies="pre_floorplan",
        maps_to={"macro": "manual_placement"},
        description=(
            "Require manual hard-macro placement. When true, macro_placement stops "
            "unless macro.placements and config/macro_location.tcl contain placements. "
            "When false, an empty placement set uses the configured engine (iFP or DreamPlace)."
        ),
        example="true",
    ),
    ParamSchema(
        param="macro.placements",
        group="macro",
        name="placements",
        type="json",
        default=[],
        applies="macro_placement",
        maps_to={"macro": "placements"},
        description=(
            "Manual hard-macro placements rendered into config/macro_location.tcl. "
            "Each entry is {instance, x, y, orientation} with micron coordinates. "
            "Instances are fixed and bypass the configured engine (iFP or DreamPlace)."
        ),
        example='[{"instance": "u0", "x": 10.0, "y": 20.0, "orientation": "R0"}]',
    ),
)
