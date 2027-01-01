"""Resolve the current editable catalogue separately from recorded step inputs."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.data.config_params.capabilities import (
    DIE_MODE,
    parameter_support,
    workspace_outline,
)
from chipcompiler.data.config_params.common import ConfigTarget, ParamSchema
from chipcompiler.data.config_params.floorplan import CORE_MARGIN, is_explicit_core_margin
from chipcompiler.data.config_params.scope import step_key
from chipcompiler.data.flow.controls import MODE_PARAM, SNAPSHOT_ALIAS, normalize_geometry_layer
from chipcompiler.data.parameter import Parameters
from chipcompiler.data.parameter_schema import parse_toml_params
from chipcompiler.data.parameter_targets import MISSING, stored_value
from chipcompiler.data.schema_versions import PARAMS_TOML, ensure_supported_schema_version
from chipcompiler.data.step_parameters import step_values
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.config import _merge_payload
from chipcompiler.data.workspace.config_manifest import DERIVED_CONFIG_MANIFEST_FILENAME
from chipcompiler.data.workspace.parameters import (
    PARAM_SOURCES_KEY,
    canonical_workspace_parameters,
    workspace_param_diff,
    workspace_param_value,
)
from chipcompiler.data.workspace.paths import workspace_config_paths

from ..files import MIB
from ..reader import Workspace, mapping
from .consumption import observed_parameters
from .recorded import Observation, Run
from .values import display, normalized

_SOURCES = {"cli", "ecc.toml", "project.json", "workspace", "default"}
_PRIORITY = ("conflict", "drift", "overridden", "adjusted", "unknown", "resolved", "not_run")


def _payload(ws: Workspace) -> dict:
    path = Path("home") / PARAMS_TOML
    data = ws.read_bytes(path)
    if data:
        try:
            document = tomllib.loads(data.decode())
            ensure_supported_schema_version(PARAMS_TOML, path, document)
            return canonical_workspace_parameters(_merge_payload(document))
        except (ValueError, RecursionError):
            pass
    ws.issue("missing_parameters", str(path))
    return {}


def _project(ws: Workspace, pdk: str | None) -> dict:
    try:
        values, errors = parse_toml_params(ws.project_params, pdk)
    except (OverflowError, TypeError, ValueError, RecursionError):
        values, errors = {}, ["invalid"]
    if errors:
        ws.issue("invalid_project_parameters", "ecc.toml")
    design = mapping(ws.project.get("base_design"))
    if "frequency_mhz" in design:
        values.setdefault("design.frequency_mhz", design["frequency_mhz"])
    return values


@dataclass
class Setting:
    key: str
    scope: str | None
    schema: ParamSchema
    first: str | None
    current: object
    drift: set[str] = field(default_factory=set)

    def status(self, obs: Observation | None, creation: object, source: str) -> str:
        if obs and obs.conflicts:
            return "conflict"
        if self.drift & {"missing_record", "unverified_config"}:
            return "unknown"
        if self.drift:
            return "drift"
        if obs and obs.config is not MISSING and obs.config != obs.value:
            return "adjusted"
        if source == "workspace" or (
            self.current is not MISSING and creation is not MISSING and creation != self.current
        ):
            return "overridden"
        if obs:
            return "resolved"
        return "unknown" if self.current is MISSING else "not_run"


class Catalog:
    """Detached view of the journal, snapshot and configuration.

    The in-memory flow and parameters satisfy the read-only journal helpers.
    No ECC workspace loader, recovery or configuration refresh is involved.
    """

    def __init__(self, ws: Workspace, run: Run):
        self.ws = ws
        self.run = run
        self.parameters = Parameters(data=_payload(ws))
        self.names = [step["name"] for step in ws.steps]
        self.attempted = {
            step["name"]
            for step in ws.steps
            if step.get("state") not in (StateEnum.Unstart.value, StateEnum.Skipped.value)
        }
        pdk = self.parameters.data.get("pdk")
        self.pdk = pdk if isinstance(pdk, str) else None
        self.project = _project(ws, self.pdk)
        self.cli = mapping(ws.read_json("home/cli-param-overrides.json", limit=MIB))
        try:
            self.cli = normalize_geometry_layer(self.cli)
        except ValueError:
            ws.issue("invalid_project_parameters", "home/cli-param-overrides.json")
        self.sources = mapping(self.parameters.data.get(PARAM_SOURCES_KEY))
        self.scoped = step_values(self.parameters.data)
        self.edits = {
            step_key(row["step"], row["key"]) if row.get("step") else row["key"]: row
            for row in workspace_param_diff(self)
        }
        spec = mapping(ws.snapshot.get("workspaceSpec")) if ws.snapshot_current else {}
        self.projected = mapping(spec.get("parameters"))
        self.configs: dict[str, dict] = {}
        self.modified: set[str] = set()
        self._load_configs()
        self.settings = {
            key: self._setting(binding.schema, binding.scope, key, binding.first)
            for key, binding in run.bindings.items()
        }
        self.fixed_outline = self._fixed_outline()
        self.observed = observed_parameters(ws)

    def _fixed_outline(self) -> bool | None:
        """Any fixed or ambiguous outline prevents automatic area edits."""
        mode = self.settings.get(DIE_MODE)
        obs = self.run.observations.get(DIE_MODE)
        if not mode or mode.drift or (obs and (obs.conflicts or obs.config != mode.current)):
            return None
        snapshot = mapping(self.ws.snapshot.get("parameters"))
        for values in (snapshot, self.parameters.data):
            state = workspace_outline(mode.current, values)
            if state is not False:
                return state
        return False

    def _load_configs(self) -> None:
        path = Path("home") / DERIVED_CONFIG_MANIFEST_FILENAME
        manifest = mapping(mapping(self.ws.read_json(path, limit=MIB)).get("files"))
        for key, config_path in workspace_config_paths(".").items():
            if config_path.suffix != ".json":
                continue
            data = self.ws.read_json(config_path, limit=4 * MIB)
            if isinstance(data, dict):
                self.configs[key] = data
            expected = mapping(manifest.get(config_path.name)).get("sha256")
            if expected and self.ws.digest(config_path, limit=4 * MIB) != expected:
                self.modified.add(key)
                self.ws.issue("modified_config", str(config_path))

    def _target_value(self, target: ConfigTarget) -> object:
        node: object = self.configs.get(target.config_key)
        for part in target.json_path:
            node = mapping(node).get(part, MISSING)
        if node is MISSING:
            return MISSING
        try:
            return target.parse(node)
        except (TypeError, ValueError, OverflowError):
            return MISSING

    def _stored(self, schema: ParamSchema, scope: str | None, drift: set[str]) -> object:
        if schema.param in (MODE_PARAM, SNAPSHOT_ALIAS):
            try:
                return workspace_param_value(self, schema)
            except ValueError:
                drift.add("invalid_value")
                return MISSING
        if scope is not None:
            value = self.scoped.get(scope, {}).get(schema.param, MISSING)
            if value is not MISSING:
                return value
            if schema.step_default:
                return schema.default_for(self.pdk)
        if schema.maps_to is not None:
            data = self.parameters.data
            if schema.param != CORE_MARGIN.param or is_explicit_core_margin(data):
                return stored_value(data, schema.maps_to)
        target = schema.config_target
        if target is None:
            return MISSING
        if target.element is None:
            return self._target_value(target)
        # Recover an implicit list-valued input from the persisted template,
        # including workspaces that predate engineering snapshots.
        parts: dict[int, object] = {}
        for part in schema.config_targets:
            value = self._target_value(part)
            if value is MISSING or part.element is None:
                return MISSING
            if parts.setdefault(part.element, value) != value:
                drift.add("divergent_config")
                return MISSING
        return (
            [parts[i] for i in range(len(parts))]
            if set(parts) == set(range(len(parts)))
            else MISSING
        )

    def _setting(
        self, schema: ParamSchema, scope: str | None, key: str, first: str | None
    ) -> Setting:
        drift: set[str] = set()
        stored = self._stored(schema, scope, drift)
        projected = self.projected.get(key, MISSING)
        current = normalized(projected if stored is MISSING else stored, schema)
        item = Setting(key, scope, schema, first, current, drift)
        if projected is not MISSING and normalized(projected, schema) != current:
            item.drift.add("snapshot_changed")
        if any(target.config_key in self.modified for target in schema.config_targets):
            item.drift.add("modified_config")
        edit = self.edits.get(key)
        if edit and normalized(edit.get("value"), schema) != current:
            item.drift.add("journal_mismatch")
        if edit and key in self.cli and normalized(edit.get("baseline"), schema) != self.cli[key]:
            item.drift.add("baseline_mismatch")
        obs = self.run.observations.get(key)
        if obs and current is not MISSING and obs.value != current:
            item.drift.add("resolved_changed")
        if obs and schema.config_targets and obs.config is MISSING:
            item.drift.add("unverified_config")
        if (
            not obs
            and self.attempted
            and (
                schema.workspace_wide
                or self.attempted.intersection([scope] if scope else schema.steps)
            )
        ):
            item.drift.add("missing_record")
        return item

    def _row(self, item: Setting) -> dict:
        key, schema = item.key, item.schema
        obs = self.run.observations.get(key)
        source = self.sources.get(key, obs.source if obs else "unknown")
        edit = self.edits.get(key)
        if edit:
            source = "workspace"
        elif key in self.cli:
            source = "cli"
        if not isinstance(source, str) or source not in _SOURCES:
            source = "unknown"
        creation = self.cli.get(key, edit["baseline"] if edit else MISSING)
        default = obs.default if obs else MISSING
        values = {
            "default": schema.default_for(self.pdk) if default is MISSING else default,
            "project": self.project.get(key, MISSING),
            "creation": creation,
            "current": item.current,
        }
        row: dict = {
            "key": key,
            "step": item.scope,
            "type": schema.type,
            "unit": schema.unit or "",
            "firstAffected": item.first,
            "outputOnly": schema.output_only,
            "support": parameter_support(
                schema,
                fixed_outline=self.fixed_outline,
                observed=(
                    obs is not None
                    and not item.drift
                    and not obs.conflicts
                    and key in self.observed
                    and self.observed[key] == obs.config == obs.value == item.current
                ),
            ),
            "source": source,
            "status": item.status(obs, creation, source),
        }
        if schema.range:
            row["range"] = list(schema.range)
        if choices := schema.choices_for(self.pdk):
            row["choices"] = list(choices)
        conflicts = item.drift.copy()
        if obs:
            conflicts.update(obs.conflicts)
            row["recordedAt"] = obs.steps
            if not obs.conflicts:
                values.update(resolved=obs.value, config=obs.config)
        if conflicts:
            row["drift"] = sorted(conflicts)
        for name, value in values.items():
            if value is not MISSING:
                row[name] = display(value, schema)
        return row

    def rows(self) -> list[dict]:
        return sorted(
            (self._row(item) for item in self.settings.values()),
            key=lambda row: (
                _PRIORITY.index(row["status"]),
                row["source"] in {"default", "unknown"},
                row["key"],
            ),
        )
