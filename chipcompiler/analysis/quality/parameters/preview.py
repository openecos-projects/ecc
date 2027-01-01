"""Validate a hypothetical, atomic workspace parameter batch in memory."""

import json
import math
import re
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from functools import cache

from chipcompiler.data.config_params.capabilities import native_support, recommendation_allowed
from chipcompiler.data.config_params.scope import (
    STEP_PARAMS_KEY,
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    split_step_key,
)
from chipcompiler.data.flow.controls import SNAPSHOT_ALIAS, canonical_key, normalize_geometry_layer
from chipcompiler.data.parameter import update_parameters
from chipcompiler.data.parameter_schema import (
    ResolvedParam,
    build_backend_overrides,
    build_config_overrides,
    build_step_params,
    lookup_schema,
    parse_value,
    validate_schema_type,
    validate_value,
)
from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.data.tool.config_reads import step_config_reads
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.data.workspace.macro_location import validate_placements
from chipcompiler.data.workspace.sdc_inputs import validate_frequency_edit
from chipcompiler.data.workspace.sizer import SizerEditError, rc_edits, validate_rc_edits

from ..reader import mapping, records
from .catalog import Catalog, Setting
from .recorded import CandidateChecker, ParameterSnapshot
from .values import REDACTED, Fingerprints, configured, display, numeric_text

_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_.:@-]{0,127}")


@dataclass(frozen=True)
class Change:
    item: Setting
    value: object

    @property
    def changed(self) -> bool:
        return self.value != self.item.current

    def record(self) -> dict:
        schema = self.item.schema
        return {
            "key": self.item.key,
            "before": display(self.item.current, schema),
            "after": display(self.value, schema),
            "firstAffected": self.item.first,
            "changed": self.changed,
        }

    def resolved(self) -> ResolvedParam:
        schema = self.item.schema
        return ResolvedParam(
            schema.param, self.value, schema.default, "workspace", schema, self.item.scope
        )


def _check(catalog: Catalog, key: str, raw: str) -> tuple[str, object] | str:
    scope, name = split_step_key(key)
    schema = lookup_schema(name)
    if not schema:
        return "unknown_parameter"
    if schema.pdk_target is not None:
        return "parameter_requires_refresh"
    if native_support(schema) == "unsupported":
        return "unsupported_native_parameter"
    if scope is not None and not is_step_scoped(schema):
        return "parameter_not_applicable"
    try:
        check_parameter_step(schema, scope)
    except ParameterStepError as exc:
        return exc.code
    canonical = canonical_key(key)
    if canonical not in catalog.settings:
        return "invalid_scope"
    item = catalog.settings[canonical]
    if item.current is MISSING:
        return "missing_parameters"
    observation = catalog.run.observations.get(canonical)
    if item.drift - {"resolved_changed", "missing_record", "unverified_config"} or (
        observation and observation.conflicts
    ):
        return "conflicting_evidence"
    try:
        value, error = validate_schema_type(parse_value(raw, schema), schema)
        if error or validate_value(value, schema, catalog.pdk):
            return "invalid_parameter"
        # JSON payloads can contain nested non-finite values, and list-valued
        # parameters can have more than one fixed-index config destination.
        json.dumps(value, allow_nan=False)
        indices = {t.element for t in schema.config_targets if t.element is not None}
        if indices and (not isinstance(value, list) or len(value) != max(indices) + 1):
            return "invalid_parameter"
        # Some legacy configs store a physical quantity as a string.
        if (
            schema.type == "str"
            and schema.unit
            and isinstance(value, str)
            and not math.isfinite(float(value))
        ):
            return "invalid_parameter"
        for target in schema.config_targets:
            target.render(value)
        if schema.param == "macro.placements":
            rows = records(value)
            if not isinstance(value, list) or len(rows) != len(value) or validate_placements(rows):
                return "invalid_parameter"
    except (TypeError, ValueError, OverflowError, RecursionError):
        return "invalid_parameter"
    try:
        validate_frequency_edit(catalog.parameters.data, name, value)
    except (ValueError, TypeError, OverflowError):
        return "invalid_frequency"
    return key, value


def _placement(catalog: Catalog, changes: Sequence[Change]) -> tuple[dict, str | None]:
    """Use ECC's pure profile resolver supplied by the CLI, never a worker."""
    if not any(change.item.scope == StepEnum.PLACEMENT.value for change in changes):
        return {}, None
    resolve = catalog.ws.placement_resolver
    base = catalog.configs.get("placeopt")
    if resolve is None or not base:
        return {}, "unavailable_profile"
    try:
        data = deepcopy(catalog.parameters.data)
        resolved = [change.resolved() for change in changes if change.changed]
        patch = build_backend_overrides(resolved)
        patch[STEP_PARAMS_KEY] = build_step_params(resolved)
        patch[CONFIG_OVERRIDES_KEY] = build_config_overrides(resolved)
        profile = resolve(deepcopy(base), update_parameters(patch, data), catalog.pdk)
    except (ImportError, OSError):
        return {}, "unavailable_profile"
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {}, "invalid_placement"
    return mapping(profile), None


def _target_conflicts(catalog: Catalog, changes: Sequence[Change]) -> list[dict]:
    """Different keys can address the same field for the same consuming step."""
    readers = {
        step["name"]: step_config_reads(step["name"], step.get("tool")) for step in catalog.ws.steps
    }
    written: dict[tuple[str, str, tuple[str, ...]], object] = {}
    conflicts = []
    for change in changes:
        item = change.item
        conflict = False
        for target in item.schema.config_targets:
            value = target.render(change.value)
            for step, reads in readers.items():
                if item.scope is not None and item.scope != step:
                    continue
                if not any(read.overlaps(target.config_key, target.json_path) for read in reads):
                    continue
                address = step, target.config_key, target.json_path
                if written.setdefault(address, value) != value:
                    conflict = True
        if conflict:
            conflicts.append({"key": item.key, "code": "conflicting_config_target"})
    return conflicts


def _parse(catalog: Catalog, overrides: Sequence[str]) -> tuple[list[Change], list[dict]]:
    typed: list[tuple[str, object]] = []
    errors: list[dict] = []
    if not catalog.names or len(set(catalog.names)) != len(catalog.names):
        return [], [{"key": "", "code": "invalid_flow"}]
    if not catalog.parameters.data:
        return [], [{"key": "", "code": "missing_parameters"}]
    seen: set[str] = set()
    for pair in overrides:
        key, separator, raw = pair.partition("=")
        key = key.strip()
        if not separator or not _KEY.fullmatch(key) or ".." in key:
            errors.append({"key": "", "code": "malformed_override"})
            continue
        if key in seen:
            errors.append({"key": key, "code": "conflicting_parameter_patch"})
            continue
        seen.add(key)
        change = _check(catalog, key, raw.strip())
        if isinstance(change, str):
            errors.append({"key": key, "code": change})
        else:
            typed.append(change)
    try:
        values = normalize_geometry_layer(dict(typed))
    except ValueError:
        errors.append({"key": SNAPSHOT_ALIAS, "code": "invalid_parameter_patch"})
        return [], errors
    changes = [Change(catalog.settings[key], value) for key, value in values.items()]
    if len(changes) > 1:
        errors.extend(_target_conflicts(catalog, changes))
    if not errors:
        edits = rc_edits((change.item.schema, change.value) for change in changes if change.changed)
        try:
            validate_rc_edits(catalog.configs.get("optimization"), edits, require_active=True)
        except SizerEditError as exc:
            errors.append({"key": exc.key, "code": exc.code})
    return changes, errors


def _profile_value(item: Setting, profile: dict) -> object:
    target = item.schema.config_target
    if not target or target.element is not None:
        return MISSING
    node: object = profile
    for name in target.json_path:
        node = mapping(node).get(name, MISSING)
    if node is MISSING:
        return MISSING
    try:
        return configured(target.parse(node), item.schema)
    except (TypeError, ValueError, OverflowError):
        return MISSING


def _candidate_text(item: Setting, target: object, pdk: str | None) -> str | None:
    """Match the typed values a browser can faithfully send as one CLI override."""
    schema = item.schema
    if type(target) not in (str, int, float, bool) or schema.type not in {
        "str",
        "int",
        "float",
        "bool",
    }:
        return None
    if isinstance(target, str):
        if not target or schema.type != "str":
            return None
        if not schema.choices_for(pdk):
            # Older templates store some numeric controls as text. Free-form
            # strings and formatting-only edits cannot become recommendations.
            before, after = numeric_text(item.current), numeric_text(target)
            if (
                numeric_text(schema.default_for(pdk)) is None
                or before is None
                or after is None
                or before == after
            ):
                return None
    elif schema.type == "str" or isinstance(target, bool) != (schema.type == "bool"):
        return None
    elif isinstance(target, float) and schema.type == "int" and target.is_integer():
        target = int(target)
    return None if display(target, schema) == REDACTED else str(target)


def _candidate_checker(
    catalog: Catalog, snapshot: ParameterSnapshot, changes: Sequence[Change], profile: dict
) -> CandidateChecker:
    """Validate one measured input at a time against this immutable workspace read."""
    prior = changes[0] if len(changes) == 1 else None

    @cache
    def evaluate(key: str, raw: str) -> bool:
        proposed, errors = _parse(catalog, [f"{key}={raw}"])
        if errors or not proposed[0].changed:
            return False
        change = proposed[0]
        item = change.item
        if item.scope != StepEnum.PLACEMENT.value:
            return True
        # A profile can mask an explicit edit. Check the generated field too.
        if prior and prior.item is item and prior.value == change.value:
            resolved = profile
        else:
            resolved, error = _placement(catalog, proposed)
            if error:
                return False
        return _profile_value(item, resolved) == change.value

    def check(key: str, target: object) -> bool:
        item = catalog.settings.get(key) if isinstance(key, str) else None
        if (
            not item
            or not item.first
            or item.first not in snapshot.by_step
            or not recommendation_allowed(key, fixed_outline=catalog.fixed_outline)
            or item.drift
            or item.current is MISSING
            or item.current is None
            or snapshot.values.get(key, MISSING) != item.current
        ):
            return False
        raw = _candidate_text(item, target, catalog.pdk)
        return raw is not None and evaluate(key, raw)

    return check


def _apply_profile(
    catalog: Catalog, profile: dict, values: dict[str, object], fingerprints: Fingerprints
) -> bool:
    """One knob can affect many generated placement settings. Require every field."""
    for item in catalog.settings.values():
        if item.scope != StepEnum.PLACEMENT.value:
            continue
        value = _profile_value(item, profile)
        if value is MISSING or item.key not in values:
            return False
        encoded = fingerprints.comparable(value, item.schema)
        if encoded is MISSING:
            return False
        values[item.key] = encoded
    return True


def _projected_prefixes(
    catalog: Catalog, changes: Sequence[Change], snapshot: ParameterSnapshot, profile: dict
) -> dict[str, str]:
    """Only project scalar edits with a confirmed, direct config mapping."""
    if not changes:
        return {}
    values = snapshot.values.copy()
    blocked = {
        item.first
        for item in catalog.settings.values()
        if item.first and item.drift - {"unverified_config", "missing_record"}
    }
    fingerprints = Fingerprints(catalog.ws)
    placement = StepEnum.PLACEMENT.value
    if any(
        change.changed and change.item.scope == placement for change in changes
    ) and not _apply_profile(catalog, profile, values, fingerprints):
        blocked.add(placement)
    for change in changes:
        item = change.item
        if not item.first or not change.changed:
            continue
        if item.scope == placement:
            continue
        if not is_step_scoped(item.schema) and any(
            target.config_key == "placeopt" for target in item.schema.config_targets
        ):
            # A global assignment can be masked by a placement override.
            blocked.add(placement)
        obs = catalog.run.observations.get(item.key)
        if (
            not obs
            or item.key not in values
            or (item.schema.config_targets and obs.config != obs.value)
            or not isinstance(change.value, int | float | bool | str)
        ):
            blocked.add(item.first)
            continue
        value = fingerprints.comparable(change.value, item.schema)
        if value is MISSING:
            blocked.add(item.first)
            continue
        values[item.key] = value
    return catalog.run.prefixes(values, blocked)


def preview(
    catalog: Catalog, overrides: Sequence[str], snapshot: ParameterSnapshot
) -> tuple[dict, dict[str, str], CandidateChecker]:
    """Project the same suffix invalidation as ECC's parameter apply operation.

    A batch containing only unchanged values leaves the flow intact. For a
    mixed batch the engine computes the boundary over *all* submitted keys,
    including unchanged entries, before checking whether the batch is dirty.
    """
    changes, errors = _parse(catalog, overrides) if overrides else ([], [])
    profile: dict = {}
    if not errors and any(change.changed for change in changes):
        profile, error = _placement(catalog, changes)
        if error:
            errors.append({"key": "", "code": error})
    if errors:
        changes = []
    boundaries = {change.item.first for change in changes}
    names = catalog.names
    start = len(names)
    if any(change.changed for change in changes):
        start = next((i for i, name in enumerate(names) if name in boundaries), len(names))
    affected = names[start:]
    completed = [
        step["name"] for step in catalog.ws.steps if step.get("state") == StateEnum.Success.value
    ]
    result = {
        "valid": not errors,
        "changes": [change.record() for change in changes],
        "errors": errors,
        "firstAffected": affected[0] if affected else None,
        "affected": affected,
        "invalidated": [name for name in completed if name in affected],
        "retained": [name for name in completed if name not in affected],
    }
    return (
        result,
        _projected_prefixes(catalog, changes, snapshot, profile),
        _candidate_checker(catalog, snapshot, changes, profile),
    )
