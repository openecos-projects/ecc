"""Compatibility exports for the original Python API."""

from chipcompiler.project.config.fields import (
    _FIELD_INDEX,
    FREQUENCY_ERROR,
    FREQUENCY_TYPE_ERROR,
    PROJECT_FIELDS,
    ProjectField,
    declaration_errors,
    lookup_project_field,
    parse_project_field_values,
    project_field_type_errors,
    update_design_rtl_list,
    validate_project_field_value,
)

__all__ = [
    "FREQUENCY_ERROR",
    "FREQUENCY_TYPE_ERROR",
    "PROJECT_FIELDS",
    "ProjectField",
    "_FIELD_INDEX",
    "declaration_errors",
    "lookup_project_field",
    "parse_project_field_values",
    "project_field_type_errors",
    "update_design_rtl_list",
    "validate_project_field_value",
]
