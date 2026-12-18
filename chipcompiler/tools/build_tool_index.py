"""Build-time generator for `chipcompiler/tools/tool-index.v1.json` (S2).

Scans trusted first-party packaged `chipcompiler/tools/*/tool.toml` manifests
and emits a deterministic read-only index bundled inside the ECC package.
Runtime NEVER scans user project directories for untrusted Python plugins.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
INDEX_PATH = TOOLS_DIR / "tool-index.v1.json"
TRUSTED_ENTRYPOINT_PREFIX = "chipcompiler.tools."


def _validate_entrypoint(value: str | None, *, field: str, tool_id: str) -> None:
    if value is None:
        return
    if not value.startswith(TRUSTED_ENTRYPOINT_PREFIX) or ":" not in value:
        raise ValueError(
            f"Untrusted or malformed {field} for tool '{tool_id}': {value!r} "
            f"(must start with '{TRUSTED_ENTRYPOINT_PREFIX}' and contain ':')"
        )


def build_tool_index(tools_dir: Path = TOOLS_DIR) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for manifest_path in sorted(tools_dir.glob("*/tool.toml")):
        data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        if data.get("schema_version") != 1:
            raise ValueError(f"{manifest_path}: schema_version must be 1")
        tool_id = str(data["tool_id"])
        if tool_id in seen_ids:
            raise ValueError(f"Duplicate tool_id '{tool_id}' in {manifest_path}")
        seen_ids.add(tool_id)

        _validate_entrypoint(data.get("adapter_entrypoint"), field="adapter_entrypoint", tool_id=tool_id)
        _validate_entrypoint(data.get("extractor_entrypoint"), field="extractor_entrypoint", tool_id=tool_id)
        _validate_entrypoint(data.get("fallback_entrypoint"), field="fallback_entrypoint", tool_id=tool_id)

        entries.append(
            {
                "tool_id": tool_id,
                "package": str(data["package"]),
                "kind": str(data["kind"]),
                "capabilities": list(data.get("capabilities", [])),
                "adapter_entrypoint": str(data["adapter_entrypoint"]),
                "extractor_entrypoint": data.get("extractor_entrypoint"),
                "fallback_entrypoint": data.get("fallback_entrypoint"),
                "rules_path": data.get("rules_path"),
                "expects_tool_result_json": bool(data.get("expects_tool_result_json", False)),
                "supported_versions": list(data.get("supported_versions", ["*"])),
                "deferred": bool(data.get("deferred", False)),
                "skip_dependency_check": bool(data.get("skip_dependency_check", False)),
                "closes_db_after_step": bool(data.get("closes_db_after_step", False)),
            }
        )

    return {
        "schema_version": 1,
        "tools": entries,
    }


def write_tool_index(tools_dir: Path = TOOLS_DIR, output_path: Path = INDEX_PATH) -> dict[str, Any]:
    index = build_tool_index(tools_dir)
    output_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return index


if __name__ == "__main__":
    result = write_tool_index()
    print(f"Generated {INDEX_PATH} with {len(result['tools'])} tools.")
