"""Build-time generator for `chipcompiler/tools/tool-index.v1.json` (S2).

Scans trusted first-party packaged `chipcompiler/tools/*/tool.toml` manifests
and emits a deterministic read-only index bundled inside the ECC package.
Runtime NEVER scans user project directories for untrusted Python plugins.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
INDEX_PATH = TOOLS_DIR / "tool-index.v1.json"
MANIFEST_SCHEMA_PATH = TOOLS_DIR.parent.parent / "contracts" / "tool-manifest.v1.schema.json"
TRUSTED_ENTRYPOINT_PREFIX = "chipcompiler.tools."


def _validate_entrypoint(value: str | None, *, field: str, tool_id: str) -> None:
    if value is None:
        return
    if not value.startswith(TRUSTED_ENTRYPOINT_PREFIX) or ":" not in value:
        raise ValueError(
            f"Untrusted or malformed {field} for tool '{tool_id}': {value!r} "
            f"(must start with '{TRUSTED_ENTRYPOINT_PREFIX}' and contain ':')"
        )


def _validate_against_schema(data: dict[str, Any], manifest_path: Path) -> None:
    if not MANIFEST_SCHEMA_PATH.is_file():
        return
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return
    schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    errs = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errs:
        formatted = "; ".join(
            f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs
        )
        raise ValueError(
            f"{manifest_path} failed tool-manifest.v1.schema.json validation: {formatted}"
        )


def build_tool_index(tools_dir: Path = TOOLS_DIR) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    manifest_digests: dict[str, str] = {}
    seen_ids: set[str] = set()

    for manifest_path in sorted(tools_dir.glob("*/tool.toml")):
        raw_bytes = manifest_path.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
        _validate_against_schema(data, manifest_path)
        if data.get("schema_version") != 1:
            raise ValueError(f"{manifest_path}: schema_version must be 1")
        tool_id = str(data["tool_id"])
        if tool_id in seen_ids:
            raise ValueError(f"Duplicate tool_id '{tool_id}' in {manifest_path}")
        seen_ids.add(tool_id)

        _validate_entrypoint(data.get("entry"), field="entry", tool_id=tool_id)
        provides_clean: list[dict[str, Any]] = []
        for prov in data.get("provides", []):
            _validate_entrypoint(
                prov.get("extractor"), field="provides[].extractor", tool_id=tool_id
            )
            _validate_entrypoint(prov.get("fallback"), field="provides[].fallback", tool_id=tool_id)
            clean_prov: dict[str, Any] = {
                "capability": str(prov["capability"]),
                "major": int(prov["major"]),
                "transport": str(prov["transport"]),
                "result_protocol": str(prov["result_protocol"]),
            }
            if prov.get("mode") is not None:
                clean_prov["mode"] = str(prov["mode"])
            if prov.get("backends"):
                clean_prov["backends"] = [str(b) for b in prov["backends"]]
            if prov.get("extractor") is not None:
                clean_prov["extractor"] = str(prov["extractor"])
            if prov.get("fallback") is not None:
                clean_prov["fallback"] = str(prov["fallback"])
            provides_clean.append(clean_prov)

        entry: dict[str, Any] = {
            "schema_version": 1,
            "tool_id": tool_id,
            "distribution": str(data["distribution"]),
            "ownership": str(data["ownership"]),
            "adapter_api": int(data["adapter_api"]),
            "entry": str(data["entry"]),
            "deferred": bool(data.get("deferred", False)),
            "skip_dependency_check": bool(data.get("skip_dependency_check", False)),
            "db_lifetime": str(data.get("db_lifetime", "shared")),
            "provides": provides_clean,
        }
        if data.get("local_rules_path") is not None:
            entry["local_rules_path"] = str(data["local_rules_path"])

        entries.append(entry)
        manifest_digests[tool_id] = hashlib.sha256(raw_bytes).hexdigest()

    return {
        "schema_version": 1,
        "manifest_digests": manifest_digests,
        "tools": entries,
    }


def write_tool_index(tools_dir: Path = TOOLS_DIR, output_path: Path = INDEX_PATH) -> dict[str, Any]:
    index = build_tool_index(tools_dir)
    output_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return index


if __name__ == "__main__":
    result = write_tool_index()
    print(f"Generated {INDEX_PATH} with {len(result['tools'])} tools.")
