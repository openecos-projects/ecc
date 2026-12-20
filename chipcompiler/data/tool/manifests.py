"""Read tool descriptors without importing a provider or activating a plugin."""

import json
import os
import tomllib
from pathlib import Path

from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.diagnostics.core.model import ToolLoadError

TOOLS_DIR = Path(__file__).resolve().parents[2] / "tools"
TOOL_INDEX_PATH = TOOLS_DIR / "tool-index.v1.json"


def plugin_paths() -> tuple[Path, ...]:
    entries = os.environ.get("ECOS_TOOL_PLUGIN_MANIFESTS", "").split(os.pathsep)
    return tuple(path for entry in entries if (path := Path(entry.strip())).is_file())


def _load_index_raw(index_path: Path = TOOL_INDEX_PATH) -> list[ToolManifest]:
    if not index_path.is_file():
        return []
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ToolLoadError(
            "tool-index",
            "tool-index.v1.json has invalid schema_version",
            code="contract.incompatible_schema",
        )
    return [ToolManifest.from_dict(item) for item in raw.get("tools", [])]


def list_tool_manifests(
    *,
    index_path: Path = TOOL_INDEX_PATH,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> tuple[ToolManifest, ...]:
    """Return all registered tool manifests from build-time index and plugin manifests."""
    merged: dict[str, ToolManifest] = {}
    for m in _load_index_raw(index_path):
        merged[m.tool_id] = m
    for path in plugin_paths():
        m = ToolManifest.from_dict(tomllib.loads(path.read_text(encoding="utf-8")))
        merged[m.tool_id] = m
    for m in extra_manifests:
        merged[m.tool_id] = m
    return tuple(merged.values())


def get_tool_manifest(
    tool_id: str,
    *,
    index_path: Path = TOOL_INDEX_PATH,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> ToolManifest | None:
    for m in list_tool_manifests(index_path=index_path, extra_manifests=extra_manifests):
        if m.tool_id == tool_id:
            return m
    return None


def resolve_capability_providers(
    capability: str,
    *,
    index_path: Path = TOOL_INDEX_PATH,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> tuple[ToolManifest, ...]:
    """Discover all tool manifests providing *capability* (accepts 'cap@1' or bare 'cap')."""
    matched: list[ToolManifest] = []
    for m in list_tool_manifests(index_path=index_path, extra_manifests=extra_manifests):
        if capability in m.capabilities or any(p.capability == capability for p in m.provides):
            matched.append(m)
    return tuple(matched)
