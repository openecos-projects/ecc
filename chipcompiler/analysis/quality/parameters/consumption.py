"""Only a committed, attempt-specific iRT printConfig receipt proves consumption."""

import hashlib
import json
import re
from pathlib import Path

from chipcompiler.data.config_params import irt
from chipcompiler.data.config_params.capabilities import native_support
from chipcompiler.data.parameter_schema import list_schemas
from chipcompiler.data.types import StepEnum, ToolName

from ..files import MIB
from ..reader import Workspace, identifier, mapping, records

RECEIPT = Path("analysis/parameter-consumption.v1.json")
_STEP = StepEnum.ROUTING.value
_TOOL = ToolName.ECC.value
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


def _verified_values(params: bytes, inputs: dict[str, str] | None = None) -> dict[str, str]:
    document = _object(params)
    if document.get("tool") != _TOOL or document.get("step") != _STEP:
        return {}
    rows = records(document.get("parameters"))
    configs = mapping(document.get("config"))
    result: dict[str, str] = {}
    for schema in list_schemas():
        target = schema.config_target
        if not target or native_support(schema) != "supported":
            continue
        config = mapping(configs.get(target.config_key))
        value = config.get(".".join(target.json_path))
        if not isinstance(value, str) or not value:
            continue
        if inputs is not None and inputs.get(target.json_path[-1]) != value:
            continue
        if [row.get("value") for row in rows if row.get("param") == schema.param] == [value]:
            result[schema.param] = value
    return result


def _receipt(attempt: str, params: bytes, keys: list[str]) -> bytes:
    # No log content, paths or parameter values are duplicated in the receipt.
    return json.dumps(
        {
            "schema_version": 1,
            "step": _STEP,
            "tool": _TOOL,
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
    values = _verified_values(params, fields) if fields else {}
    return _receipt(attempt, params, list(values)) if values else None


def observed_parameters(ws: Workspace) -> dict[str, str]:
    """Read only the receipt bound to the successful generation and its params."""
    step = ws.step(_STEP)
    if not step or step.get("tool") != _TOOL:
        return {}
    attempt = step.get("active_generation_id")
    folder = ws.step_dir(step)
    if not identifier(attempt) or not folder:
        return {}
    generation = folder / ".generations" / attempt
    raw = ws.read_bytes(generation / RECEIPT, limit=4096)
    if not raw or not ws.generation_ok(step):
        return {}
    manifest = ws.read_bytes(generation / "artifact-manifest.v1.json", limit=16 * MIB)
    if not manifest or hashlib.sha256(manifest).hexdigest() != step.get("manifest_sha256"):
        return {}
    document = _object(manifest)
    entries = [
        row for row in records(document.get("files")) if row.get("relative_path") == str(RECEIPT)
    ]
    if (
        document.get("schema_version") != 1
        or document.get("attempt_id") != attempt
        or document.get("step_id") != _STEP
        or len(entries) != 1
        or entries[0].get("size_bytes") != len(raw)
        or entries[0].get("sha256") != hashlib.sha256(raw).hexdigest()
    ):
        return {}
    request = mapping(ws.read_json(folder / "req.json", limit=MIB))
    params = ws.read_bytes(folder / "params.json", limit=MIB)
    if (
        not params
        or request.get("attempt_id") != attempt
        or request.get("step") != _STEP
        or request.get("tool") != _TOOL
    ):
        return {}
    keys = _object(raw).get("keys")
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return {}
    values = {k: v for k, v in _verified_values(params).items() if k in keys}
    # The canonical serialization also checks the source revision, schema,
    # attempt and uniqueness of keys. Older builds remain unobserved.
    return values if _receipt(attempt, params, list(values)) == raw else {}
