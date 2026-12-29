"""Only a committed, attempt-specific report of native inputs proves consumption."""

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path

from chipcompiler.data.artifacts.manifest import MANIFEST_NAME
from chipcompiler.data.config_params import irt, placeopt_native
from chipcompiler.data.config_params.capabilities import native_source, native_support
from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.config_params.placeopt_options import PLACEOPT_OPTIONS
from chipcompiler.data.config_params.scope import is_step_scoped, step_key
from chipcompiler.data.parameter_schema import list_schemas, lookup_schema
from chipcompiler.data.types import StepEnum, ToolName
from chipcompiler.utility.json import finite_number

from ..files import MIB
from ..reader import EVIDENCE_FILE, Workspace, identifier, mapping, records

RECEIPT = Path("analysis/parameter-consumption.v1.json")
_EFFECTIVE = Path("analysis/effective-config.json")


_CONFIG = re.compile(
    rb"^\[RT [^\]\r\n]{1,150} DataManager\.cpp:\d+ Info printConfig\] ([^\r\n]*)\r?$", re.M
)
_ANSI = re.compile(rb"\x1b\[[0-9;]*m")


def _inputs(output: bytes) -> dict[str, str]:
    """Parse exactly one complete INPUT section. Ignore derived BUILD settings."""
    lines = [match[1] for match in _CONFIG.finditer(_ANSI.sub(b"", output))]
    start, end = b"RT_CONFIG_INPUT", b"RT_CONFIG_BUILD"
    if lines.count(start) != 1 or lines.count(end) != 1:
        return {}
    fields = lines[lines.index(start) + 1 : lines.index(end)]
    if len(fields) % 2:
        return {}
    result: dict[str, str] = {}
    for key, value in zip(fields[::2], fields[1::2], strict=True):
        if not re.fullmatch(rb"  [a-z][a-z0-9_]*", key) or not value.startswith(b"    "):
            return {}
        name = "-" + key[2:].decode("ascii")
        if name in result:
            return {}
        result[name] = value[4:].decode("utf-8", errors="replace")
    return result


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate field")
    return result


def _object(raw: bytes) -> dict:
    try:
        return mapping(json.loads(raw.decode(), object_pairs_hook=_unique))
    except (ValueError, RecursionError):
        return {}


def _requested_value(
    schema: ParamSchema, rows: list[dict], configs: dict
) -> str | int | float | bool | None:
    """Require a single parameter record matching its rendered config field."""
    target = schema.config_target
    if not target:
        return None
    config = mapping(configs.get(target.config_key))
    value = config.get(".".join(target.json_path))
    if schema.type == "bool":
        if not isinstance(value, bool):
            return None
        recorded = [row.get("value") for row in rows if row.get("param") == schema.param]
        return value if len(recorded) == 1 and recorded[0] is value else None
    if schema.type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        recorded = [row.get("value") for row in rows if row.get("param") == schema.param]
        return (
            value
            if len(recorded) == 1
            and not isinstance(recorded[0], bool)
            and isinstance(recorded[0], int)
            and recorded[0] == value
            else None
        )
    if schema.type == "float":
        value = finite_number(value)
        if value is None or value < 0:
            return None
    elif not isinstance(value, str) or not value:
        return None
    recorded = [target.render(row.get("value")) for row in rows if row.get("param") == schema.param]
    return value if recorded == [value] and not isinstance(recorded[0], bool) else None


def _irt_values(params: bytes, inputs: Mapping[str, str] | None = None) -> dict[str, str]:
    document = _object(params)
    if document.get("tool") != ToolName.ECC or document.get("step") != StepEnum.ROUTING:
        return {}
    rows = records(document.get("parameters"))
    configs = mapping(document.get("config"))
    result: dict[str, str] = {}
    for schema in list_schemas():
        target = schema.config_target
        if not target or target.config_key != "routing" or native_support(schema) != "supported":
            continue
        value = _requested_value(schema, rows, configs)
        if isinstance(value, str) and (inputs is None or inputs.get(target.json_path[-1]) == value):
            result[schema.param] = value
    return result


def _irt_receipt(attempt: str, params: bytes, keys: list[str]) -> bytes:
    # No log content, paths or parameter values are duplicated in the receipt.
    return json.dumps(
        {
            "schema_version": 1,
            "step": StepEnum.ROUTING,
            "tool": ToolName.ECC,
            "attempt_id": attempt,
            "source": "irt.printConfig",
            "source_version": irt.SOURCE_VERSION,
            "params_sha256": hashlib.sha256(params).hexdigest(),
            "keys": sorted(keys),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def build_receipt(attempt: str, params: bytes, output: bytes) -> bytes | None:
    fields = _inputs(output)
    values = _irt_values(params, fields) if fields else {}
    return _irt_receipt(attempt, params, list(values)) if values else None


def _placeopt_values(
    step: str, attempt: str, params: bytes, receipt: dict, effective: dict
) -> dict[str, str | int | float | bool]:
    """Cross-check native observations against both the request and the effective values."""
    for document in (receipt, effective):
        if (
            type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
            or document.get("step") != step
            or document.get("attempt_id") != attempt
        ):
            return {}
    version = receipt.get("source_version")
    # PlaceOpt publishes the installed binary version, which can differ from the
    # pinned source revision used to generate the CLI option catalogue.
    if (
        receipt.get("tool") != ToolName.PLACEOPT
        or receipt.get("source") != "placeopt.effective_config"
        or not isinstance(version, str)
        or not version.strip()
        or version == "unknown"
        or receipt.get("params_sha256") != hashlib.sha256(params).hexdigest()
    ):
        return {}
    document = _object(params)
    if document.get("step") != step or document.get("tool") != ToolName.PLACEOPT:
        return {}
    rows = records(document.get("parameters"))
    configs = mapping(document.get("config"))
    applied = mapping(effective.get("effective_params"))
    observations = records(receipt.get("records"))
    result: dict[str, str | int | float | bool] = {}
    for option in PLACEOPT_OPTIONS:
        name = option.param
        schema = lookup_schema(name)
        if not schema or not schema.applies_to(step) or not schema.config_target:
            continue
        target = schema.config_target
        if (target.config_key, target.json_path) != (option.config_key, option.json_path):
            continue
        matches = [row for row in observations if row.get("param") == name]
        if (
            len(matches) != 1
            or matches[0].get("cli_flag") != option.cli_flag
            or option.cli_flag not in placeopt_native.CLI_OPTIONS
        ):
            continue
        value = _requested_value(schema, rows, configs)
        if value is None:
            continue
        evidence = [matches[0].get("value"), applied.get(option.effective_field)]
        if target.config_key == "optimization":
            if native_source(schema) != ("supported", placeopt_native.SOURCE_VERSION):
                continue
            if name == "timing_opt.hold_margin":
                evidence.extend(
                    (
                        effective.get("hold_margin_requested_ns"),
                        effective.get(option.effective_field),
                    )
                )
        if schema.type == "bool":
            matched = all(item is value for item in evidence)
        else:
            matched = all(item == value and not isinstance(item, bool) for item in evidence)
        if matched:
            result[step_key(step, name) if is_step_scoped(schema) else name] = value
    return result


def _observed(ws: Workspace, step: dict) -> Mapping[str, str | int | float | bool]:
    name = step["name"]
    tool = step.get("tool")
    attempt = step.get("active_generation_id")
    folder = ws.step_dir(step)
    if not identifier(attempt) or not folder or not ws.generation_ok(step):
        return {}
    request = mapping(ws.read_json(folder / "req.json", limit=MIB))
    params = ws.read_bytes(folder / EVIDENCE_FILE, limit=MIB)
    if (
        not params
        or request.get("attempt_id") != attempt
        or request.get("step") != name
        or request.get("tool") != tool
    ):
        return {}
    generation = folder / ".generations" / attempt
    manifest = ws.read_bytes(generation / MANIFEST_NAME, limit=16 * MIB)
    if not manifest or hashlib.sha256(manifest).hexdigest() != step.get("manifest_sha256"):
        return {}
    document = _object(manifest)
    if (
        document.get("schema_version") != 1
        or document.get("attempt_id") != attempt
        or document.get("step_id") != name
    ):
        return {}
    files = records(document.get("files"))

    def read(path: Path, limit: int) -> bytes:
        entries = [row for row in files if row.get("relative_path") == str(path)]
        if len(entries) != 1:
            return b""
        raw = ws.read_bytes(generation / path, limit=limit)
        if not raw or entries[0].get("size_bytes") != len(raw):
            return b""
        return raw if entries[0].get("sha256") == hashlib.sha256(raw).hexdigest() else b""

    raw = read(RECEIPT, 4096)
    receipt = _object(raw)
    if not receipt:
        return {}
    if tool == ToolName.PLACEOPT:
        return _placeopt_values(name, attempt, params, receipt, _object(read(_EFFECTIVE, 4 * MIB)))

    keys = receipt.get("keys")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        return {}
    values = {k: v for k, v in _irt_values(params).items() if k in keys}
    return values if _irt_receipt(attempt, params, list(values)) == raw else {}


def observed_parameters(ws: Workspace) -> dict[str, str | int | float | bool]:
    result: dict[str, str | int | float | bool] = {}
    for step in ws.steps:
        if (
            step["name"] in (StepEnum.PLACEMENT, StepEnum.CTS, StepEnum.ROUTING)
            and step.get("tool") == ToolName.PLACEOPT
        ) or (step["name"] == StepEnum.ROUTING and step.get("tool") == ToolName.ECC):
            result.update(_observed(ws, step))
    return result
