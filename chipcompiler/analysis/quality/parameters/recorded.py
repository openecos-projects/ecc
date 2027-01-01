"""Read the parameter inputs documented by completed steps, never pending overrides."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import cast

from chipcompiler.data.config_params.common import ConfigTarget, ParamSchema
from chipcompiler.data.config_params.scope import is_step_scoped, step_key
from chipcompiler.data.flow.document import FlowDocument
from chipcompiler.data.parameter_schema import list_schemas, validate_schema_type, validate_value
from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.data.tool.config_reads import step_config_reads
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.models import Flow
from chipcompiler.data.workspace.parameters import workspace_param_step

from ..files import MIB
from ..reader import EVIDENCE_FILE, Workspace, mapping, records
from .values import Fingerprints, configured, normalized

CandidateChecker = Callable[[str, object], bool]


def _read_targets(schema: ParamSchema, step: dict) -> tuple[ConfigTarget, ...]:
    reads = step_config_reads(step["name"], step.get("tool"))
    return tuple(
        target
        for target in schema.config_targets
        if any(read.overlaps(target.config_key, target.json_path) for read in reads)
    )


def _comparison_value(value: object, schema: ParamSchema, *, has_config: bool) -> object:
    # Keep edits detectable without equating an unread setting with a verified
    # config value or offering it as a single-knob suggestion.
    if schema.config_targets and not has_config:
        return {"unverified": value}
    return value


@dataclass(frozen=True)
class ParameterSnapshot:
    values: dict[str, object]
    complete: bool
    reasons: list[str]
    by_step: dict[str, str] = field(default_factory=dict)
    preview_by_step: dict[str, str] = field(default_factory=dict)
    # The callback belongs to the current read attempt, never the report or its digest.
    checker: CandidateChecker | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Binding:
    schema: ParamSchema
    scope: str | None
    first: str | None

    def planned_value(self, value: object, steps: list[dict]) -> object:
        """A shared config can be read later than the first affected step."""
        has_config = any(
            _read_targets(self.schema, step)
            for step in steps
            if step.get("state") != StateEnum.Skipped.value
            and (self.scope is None or self.scope == step["name"])
        )
        return _comparison_value(normalized(value, self.schema), self.schema, has_config=has_config)


@dataclass
class Observation:
    schema: ParamSchema
    value: object
    default: object
    source: str
    config: object = MISSING
    steps: list[str] = field(default_factory=list)
    conflicts: set[str] = field(default_factory=set)


@dataclass
class Run:
    ws: Workspace
    observations: dict[str, Observation] = field(default_factory=dict)
    reasons: set[str] = field(default_factory=set)
    unverified: set[str] = field(default_factory=set)

    def issue(self, reason: str, step: str) -> None:
        self.reasons.add(reason)
        self.unverified.add(step)

    @cached_property
    def flow(self) -> Flow:
        return Flow(data=cast(FlowDocument, self.ws.flow.copy()), read_only=True)

    @cached_property
    def bindings(self) -> dict[str, Binding]:
        """Use the same read dependencies as workspace edits, including shared config."""
        names = {step["name"] for step in self.ws.steps}
        result = {}
        for schema in list_schemas():
            if schema.pdk_target is not None:
                continue
            if is_step_scoped(schema):
                for scope in schema.steps:
                    if scope in names:
                        result[step_key(scope, schema.param)] = Binding(schema, scope, scope)
            else:
                first = workspace_param_step(schema, self)
                if first in names or (schema.output_only and schema.in_flow(names)):
                    result[schema.param] = Binding(schema, None, first)
        return result

    def prefixes(
        self, values: dict[str, object], blocked: set[str] | None = None
    ) -> dict[str, str]:
        """Fingerprint observed inputs cumulatively from their first possible reader.

        An absent, stale or unfinished generation breaks the chain. A later
        parameter edit must leave the comparable prefix of earlier steps intact.
        """
        stop = self.unverified.union(blocked or ())
        by_first: dict[str, dict[str, object]] = {}
        for key, binding in self.bindings.items():
            if binding.first is None:
                continue
            if key in values:
                by_first.setdefault(binding.first, {})[key] = values[key]
            elif key in self.observations:
                stop.add(binding.first)
        prefix = hashlib.sha256()
        result = {}
        for step in self.ws.steps:
            name, state = step["name"], step.get("state")
            if name in stop or state not in (StateEnum.Success.value, StateEnum.Skipped.value):
                break
            record = (name, step.get("tool"), state, by_first.get(name, {}))
            prefix.update(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
            if state == StateEnum.Success.value:
                result[name] = prefix.hexdigest()
        return result

    def snapshot(self) -> ParameterSnapshot:
        """One history entry per stored knob, independent of projections and aliases."""
        values = {}
        fingerprints = Fingerprints(self.ws)
        reasons = self.reasons.copy()
        for key, obs in self.observations.items():
            if obs.schema.output_only:
                continue
            if obs.conflicts:
                reasons.update(obs.conflicts)
                continue
            value = obs.value
            if obs.config is not MISSING and obs.config != value:
                value = obs.config
            value = _comparison_value(value, obs.schema, has_config=obs.config is not MISSING)
            encoded = fingerprints.comparable(value, obs.schema)
            if encoded is MISSING:
                reasons.add("invalid_value")
            else:
                values[key] = encoded
        if not values:
            reasons.add("missing_parameters")
        return ParameterSnapshot(values, not reasons, sorted(reasons), self.prefixes(values))


def _config(schema: ParamSchema, step: dict, configs: dict, conflicts: set[str]) -> object:
    """Reassemble parameter-domain values, including multi-target lists."""
    parts: dict[int | None, object] = {}
    for target in _read_targets(schema, step):
        config = mapping(configs.get(target.config_key))
        field_name = ".".join(target.json_path)
        if field_name not in config:
            conflicts.add("missing_config")
            continue
        try:
            value = target.parse(config[field_name])
        except (TypeError, ValueError, OverflowError):
            conflicts.add("invalid_config")
            continue
        if parts.setdefault(target.element, value) != value:
            conflicts.add("divergent_config")
    if not parts:
        return MISSING
    if None in parts:
        return configured(parts[None], schema)
    if set(parts) != set(range(len(parts))):
        conflicts.add("missing_config")
        return MISSING
    return [parts[i] for i in range(len(parts))]


def _collect(run: Run, step: dict, document: dict) -> None:
    name = step["name"]
    expected = {
        schema.param: schema
        for schema in list_schemas()
        if schema.pdk_target is None and (schema.workspace_wide or schema.applies_to(name))
    }
    configs = mapping(document.get("config"))
    spec = mapping(run.ws.snapshot.get("workspaceSpec")) if run.ws.snapshot_current else {}
    family = mapping(spec.get("pdk")).get("familyId")
    pdk = family if isinstance(family, str) else None
    for raw in records(document.get("parameters")):
        param = raw.get("param")
        if not isinstance(param, str) or "value" not in raw or param not in expected:
            run.issue("unrecognized_record", name)
            continue
        schema = expected.pop(param)
        key = step_key(name, param) if is_step_scoped(schema) else param
        value = normalized(raw["value"], schema)
        source = raw.get("source")
        observation = run.observations.setdefault(
            key,
            Observation(
                schema,
                value,
                raw.get("default", MISSING),
                source if isinstance(source, str) else "unknown",
            ),
        )
        observation.steps.append(name)
        parsed, error = validate_schema_type(value, schema)
        if error or validate_value(parsed, schema, pdk, resolved=True):
            observation.conflicts.add("invalid_record")
        if value != observation.value:
            observation.conflicts.add("divergent_steps")
        config = _config(schema, step, configs, observation.conflicts)
        if config is not MISSING:
            if observation.config is not MISSING and observation.config != config:
                observation.conflicts.add("divergent_config")
            observation.config = config
    if any(not schema.output_only for schema in expected.values()):
        run.issue("incomplete_record", name)


def read_run(ws: Workspace) -> Run:
    """A step's params.json describes resolution, not native tool consumption.

    Older records do not contain generation IDs. In addition to checking the
    committed generation, match the adjacent worker request in those cases.
    Never carry a previous successful run through an invalidated step.
    """
    run = Run(ws)
    for step in ws.steps:
        if step.get("state") != StateEnum.Success.value:
            if step.get("state") not in (StateEnum.Unstart.value, StateEnum.Skipped.value):
                run.issue("incomplete_step", step["name"])
            continue
        folder = ws.step_dir(step)
        if folder is None or not ws.generation_ok(step):
            run.issue("generation_mismatch", step["name"])
            continue
        record = mapping(ws.read_json(folder / EVIDENCE_FILE, limit=MIB))
        if record.get("step") != step["name"] or record.get("tool") != step.get("tool"):
            run.issue("mismatched_record" if record else "missing_record", step["name"])
            continue
        attempt = step.get("active_generation_id")
        if not attempt:
            run.issue("legacy_generation", step["name"])
        else:
            provenance = (
                record
                if "attempt_id" in record
                else mapping(ws.read_json(folder / "req.json", limit=MIB))
            )
            if provenance.get("attempt_id") != attempt:
                run.issue("generation_mismatch", step["name"])
                continue
        _collect(run, step, record)
    return run


def parameter_snapshot(ws: Workspace) -> ParameterSnapshot:
    return read_run(ws).snapshot()


def resolved_parameters(ws: Workspace) -> dict[str, object]:
    return parameter_snapshot(ws).values
