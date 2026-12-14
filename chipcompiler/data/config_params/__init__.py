from .cts import SCHEMAS as CTS_SCHEMAS
from .db import SCHEMAS as DB_SCHEMAS
from .dreamplace import SCHEMAS as DREAMPLACE_SCHEMAS
from .dreamplace_buffering import SCHEMAS as DREAMPLACE_BUFFERING_SCHEMAS
from .dreamplace_cooptimization import SCHEMAS as DREAMPLACE_COOPTIMIZATION_SCHEMAS
from .dreamplace_legalization import SCHEMAS as DREAMPLACE_LEGALIZATION_SCHEMAS
from .dreamplace_sizing import SCHEMAS as DREAMPLACE_SIZING_SCHEMAS
from .emir import SCHEMAS as EMIR_SCHEMAS
from .filler import SCHEMAS as FILLER_SCHEMAS
from .floorplan import SCHEMAS as FLOORPLAN_SCHEMAS
from .pdk import SCHEMAS as PDK_SCHEMAS
from .rcx import SCHEMAS as RCX_SCHEMAS
from .route import SCHEMAS as ROUTE_SCHEMAS
from .sizer import SCHEMAS as SIZER_SCHEMAS
from .sta import SCHEMAS as STA_SCHEMAS

CONFIG_PARAM_SCHEMAS = (
    *DB_SCHEMAS,
    *CTS_SCHEMAS,
    *FLOORPLAN_SCHEMAS,
    *DREAMPLACE_SCHEMAS,
    *DREAMPLACE_COOPTIMIZATION_SCHEMAS,
    *DREAMPLACE_SIZING_SCHEMAS,
    *DREAMPLACE_BUFFERING_SCHEMAS,
    *DREAMPLACE_LEGALIZATION_SCHEMAS,
    *ROUTE_SCHEMAS,
    *FILLER_SCHEMAS,
    *RCX_SCHEMAS,
    *STA_SCHEMAS,
    *EMIR_SCHEMAS,
    *SIZER_SCHEMAS,
    *PDK_SCHEMAS,
)


def validate_config_registry() -> list[str]:
    seen: set[str] = set()
    errors = []
    for schema in CONFIG_PARAM_SCHEMAS:
        if schema.param in seen:
            errors.append(f"duplicate config parameter: {schema.param}")
        seen.add(schema.param)
        if schema.config_target is None and schema.pdk_target is None:
            errors.append(f"config parameter missing target: {schema.param}")
        errors.extend(schema.applies_errors())
        if schema.extra_config_targets and schema.config_target is None:
            errors.append(f"extra config targets need a primary target: {schema.param}")
        if any(target.element is not None for target in schema.config_targets) and not (
            schema.type.startswith("list[")
        ):
            errors.append(f"element targets need a list parameter: {schema.param}")
        if schema.step_default and not schema.steps:
            errors.append(f"step_default requires a step-scoped parameter: {schema.param}")
    return errors
