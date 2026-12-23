"""Bounded parameter display values and comparable, non-exporting fingerprints."""

import hashlib
import json
import math
import re
from pathlib import Path

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.data.parameter_values import parse_value

from ..files import MIB
from ..reader import Workspace, identifier, mapping

REDACTED = "[redacted]"
MAX_ITEMS = 16
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def normalized(value: object, schema: ParamSchema) -> object:
    """Some generated configs encode scalar numbers as strings."""
    if isinstance(value, str) and schema.type in {"int", "float", "bool"}:
        try:
            return parse_value(value, schema)
        except ValueError:
            pass
    return value


def configured(value: object, schema: ParamSchema) -> object:
    """Generated profiles sometimes represent an integer switch as a JSON boolean."""
    if schema.type == "int" and isinstance(value, bool):
        return int(value)
    if schema.type == "bool" and type(value) is int and value in (0, 1):
        return bool(value)
    return normalized(value, schema)


def numeric_text(value: object) -> float | None:
    if isinstance(value, str) and len(value) <= 96 and _NUMBER.fullmatch(value):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def display(value: object, schema: ParamSchema) -> object:
    """No command strings, file paths, raw JSON or arbitrary text in browser data."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 2**53 else REDACTED
    if isinstance(value, float):
        return value if math.isfinite(value) else REDACTED
    if isinstance(value, str) and len(value) <= 96:
        if value == "" or value == schema.default or value in (schema.choices or ()):
            return value
        if numeric_text(value) is not None:
            return value
        if any(value in (variant.choices or ()) for variant in schema.pdk_variants.values()):
            return value
    if (
        isinstance(value, list)
        and len(value) <= MAX_ITEMS
        and all(isinstance(item, int | float | bool | str | type(None)) for item in value)
    ):
        items = [display(item, schema) for item in value]
        if REDACTED not in items:
            return items
    return REDACTED


class Fingerprints:
    """Compare private settings without returning their text or file locations.

    Relocating a workspace should not change a knob. Two local configuration
    files must agree on both relative path and file contents. PDK files outside
    the workspace are never opened. Their version is also checked independently
    in the workspace comparison.
    """

    def __init__(self, ws: Workspace):
        self.ws = ws
        self.files: dict[Path, str | None] = {}
        bindings = mapping(ws.snapshot.get("workspaceBindings")) if ws.snapshot_current else {}
        self.pdk = mapping(bindings.get("pdk"))

    def _workspace_relative(self, path: Path) -> Path | None:
        if path.is_relative_to(self.ws.path):
            return path.relative_to(self.ws.path)
        # A declaration selects a candidate, never a location to open. Require
        # the independently sealed run to confirm it before comparing a copy.
        key = self.ws.workspace_id
        root = self.ws.project.get("root_path")
        declared = self.ws.entry.get("workspace_path")
        locations = []
        if isinstance(root, str) and root.startswith("/") and identifier(key):
            locations.append(Path(root) / key)
        if isinstance(declared, str) and declared.startswith("/"):
            locations.append(Path(declared))
        if any(path.is_relative_to(candidate) for candidate in locations):
            recorded = self.ws.recorded_workspace_path
            if not recorded or not path.is_relative_to(recorded):
                raise ValueError("unverified_workspace_path")
            return path.relative_to(recorded)
        return None

    def _portable(self, value: object) -> object:
        if isinstance(value, list):
            return [self._portable(item) for item in value]
        if isinstance(value, dict):
            return {k: self._portable(v) for k, v in value.items()}
        if not isinstance(value, str) or not value.startswith("/"):
            return value
        path = Path(value)
        if ".." in path.parts or value.startswith("//") or "\\" in value or "\0" in value:
            raise ValueError("invalid_parameter_file")
        relative = self._workspace_relative(path)
        if relative is not None:
            if str(path) != value:
                raise ValueError("invalid_parameter_file")
            if relative not in self.files and len(self.files) < MAX_ITEMS:
                self.files[relative] = self.ws.digest(relative, limit=4 * MIB)
            digest = self.files.get(relative)
            if not digest:
                raise ValueError("missing_parameter_file")
            return ("workspace", str(relative), digest)
        root = self.pdk.get("root")
        if isinstance(root, str) and root.startswith("/") and path.is_relative_to(root):
            return ("pdk", Path(root).name, self.pdk.get("version"), str(path.relative_to(root)))
        return value

    def comparable(self, value: object, schema: ParamSchema) -> object:
        visible = display(value, schema)
        if visible != REDACTED and not isinstance(visible, list):
            return visible
        try:
            raw = json.dumps(self._portable(value), allow_nan=False, sort_keys=True)
        except (TypeError, ValueError, RecursionError):
            return MISSING
        return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
