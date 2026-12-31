"""Parameters for post-CTS legalization in the PlaceOpt optimization config.

These parameters target ``cts_legalization`` in ``optimization.json`` and apply
to the ``cts`` step (which runs ``ecc-placeopt --mode ccopt_unified`` with
built-in post-CTS Abacus legalization).
"""

from .common import ConfigTarget, ParamSchema, PdkVariant
from .dreamplace import DREAMPLACE_PARAMETER_DESCRIPTIONS


def _legalization(param: str, default: object, type: str, **kwargs) -> ParamSchema:
    return ParamSchema(
        param=f"legalization.{param}",
        group="legalization",
        name=param,
        type=type,
        default=default,
        applies="cts",
        description=DREAMPLACE_PARAMETER_DESCRIPTIONS[param],
        config_target=ConfigTarget("optimization", ("cts_legalization", param)),
        **kwargs,
    )


SCHEMAS = (
    _legalization(
        "cell_padding_sites",
        1,
        "int",
        range=(0, 64),
        example="0",
        pdk_variants={"sg13g2": PdkVariant(0)},
    ),
    _legalization("single_side_cell_padding_flag", 1, "int", range=(0, 1)),
    _legalization("bndry_padding_x", 0, "int", range=(0, None), unit="dbu"),
    _legalization("bndry_padding_y", 0, "int", range=(0, None), unit="dbu"),
    _legalization("num_threads", 8, "int", range=(1, None)),
    _legalization("deterministic_flag", 1, "int", range=(0, 1)),
)
