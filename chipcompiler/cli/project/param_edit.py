"""Pure ecc.toml parameter edits shared by single and batch commands."""

from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.data.step_parameters import STEP_TABLE


def set_parameter(text: str, schema, value: object, step: str | None = None) -> str:
    table, name = parameter_location(schema, step)
    updated = set_scoped_key(text, table, name, value)
    if schema.pdk_target is not None:
        cleaned = remove_scoped_key(updated, "params.pdk", schema.name)
        if cleaned is not None:
            updated = cleaned
    return updated


def unset_parameter(text: str, schema, step: str | None = None) -> str | None:
    table, name = parameter_location(schema, step)
    result = remove_scoped_key(text, table, name)
    if schema.pdk_target is not None:
        legacy = remove_scoped_key(
            result if result is not None else text, "params.pdk", schema.name
        )
        if legacy is not None:
            return legacy
    return result


def parameter_location(schema, step: str | None = None) -> tuple[str, str]:
    """The ``ecc.toml`` table and key of *schema*; a step value lives under ``params.step``."""
    if schema.pdk_target is not None:
        return "pdk.overrides", schema.pdk_target
    group, _, name = schema.param.rpartition(".")
    if step is not None:
        return f"params.{STEP_TABLE}.{step}.{group}", name
    return f"params.{group}", name
