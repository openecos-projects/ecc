"""Only a committed, attempt-specific report of native inputs proves consumption."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from chipcompiler.data.config_params import irt, sizer_native
from chipcompiler.data.config_params.capabilities import native_support
from chipcompiler.data.parameter_schema import list_schemas
from chipcompiler.data.types import SkippableStepEnum, StepEnum, ToolName
from chipcompiler.utility.json import finite_number

from ..files import MIB
from ..reader import Workspace, identifier, mapping, records

RECEIPT = Path("analysis/parameter-consumption.v1.json")


class _Contract(NamedTuple):
    step: str
    tool: str
    config: str
    source: str
    version: str


_ROUTING = _Contract(
    StepEnum.ROUTING.value, ToolName.ECC.value, "routing", "irt.printConfig", irt.SOURCE_VERSION
)
_SIZING = _Contract(
    SkippableStepEnum.TIMING_OPT.value,
    ToolName.SIZER.value,
    "sizer",
    "sizer.ReportOptions.hold",
    sizer_native.SOURCE_VERSION,
)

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


def _verified_values(
    contract: _Contract, params: bytes, inputs: Mapping[str, str | float] | None = None
) -> dict[str, str | float]:
    document = _object(params)
    if document.get("tool") != contract.tool or document.get("step") != contract.step:
        return {}
    rows = records(document.get("parameters"))
    configs = mapping(document.get("config"))
    result: dict[str, str | float] = {}
    for schema in list_schemas():
        target = schema.config_target
        if (
            not target
            or target.config_key != contract.config
            or native_support(schema) != "supported"
        ):
            continue
        config = mapping(configs.get(target.config_key))
        value = config.get(".".join(target.json_path))
        if schema.type == "float":
            if (quantity := finite_number(value)) is None or quantity < 0:
                continue
            value = quantity
        elif not isinstance(value, str) or not value:
            continue
        if inputs is not None and inputs.get(target.json_path[-1]) != value:
            continue
        recorded = [row.get("value") for row in rows if row.get("param") == schema.param]
        if recorded == [value] and not isinstance(recorded[0], bool):
            result[schema.param] = value
    return result


def _receipt(contract: _Contract, attempt: str, params: bytes, keys: list[str]) -> bytes:
    # No log content, paths or parameter values are duplicated in the receipt.
    return json.dumps(
        {
            "schema_version": 1,
            "step": contract.step,
            "tool": contract.tool,
            "attempt_id": attempt,
            "source": contract.source,
            "source_version": contract.version,
            "params_sha256": hashlib.sha256(params).hexdigest(),
            "keys": sorted(keys),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def build_receipt(attempt: str, params: bytes, output: bytes) -> bytes | None:
    fields = _inputs(output)
    values = _verified_values(_ROUTING, params, fields) if fields else {}
    return _receipt(_ROUTING, attempt, params, list(values)) if values else None


def build_hold_receipt(
    attempt: str, params: bytes, passes: Sequence[Mapping[str, str | float]]
) -> bytes | None:
    if not passes:
        return None
    matched = set(_verified_values(_SIZING, params, passes[0]))
    for observed in passes[1:]:
        matched.intersection_update(_verified_values(_SIZING, params, observed))
    return _receipt(_SIZING, attempt, params, sorted(matched)) if matched else None


def _observed(ws: Workspace, contract: _Contract) -> dict[str, str | float]:
    """Read only the receipt bound to the successful generation and its params."""
    step = ws.step(contract.step)
    if not step or step.get("tool") != contract.tool:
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
        or document.get("step_id") != contract.step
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
        or request.get("step") != contract.step
        or request.get("tool") != contract.tool
    ):
        return {}
    keys = _object(raw).get("keys")
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return {}
    values = {k: v for k, v in _verified_values(contract, params).items() if k in keys}
    # The canonical serialization also checks the source revision, schema,
    # attempt and uniqueness of keys. Older builds remain unobserved.
    return values if _receipt(contract, attempt, params, list(values)) == raw else {}


def observed_parameters(ws: Workspace) -> dict[str, str | float]:
    return _observed(ws, _ROUTING) | _observed(ws, _SIZING)
