"""S2 Build-Time Tool Index Registry & Typed Loader (SPI-01..04, SPI-16, SPI-17).

Reads trusted `tool-index.v1.json` generated at build time from packaged
`chipcompiler/tools/*/tool.toml` manifests:
- `load_tool_adapter()` raises typed `ToolLoadError` (never returns None — SPI-04).
- Rejects any untrusted entrypoint outside `chipcompiler.tools.` (`tool.untrusted_entrypoint` —
  SPI-17).
- Supports dynamic capability resolution across multiple engine providers (SPI-01 / SPI-02).
- Supports version-bound `ToolDiagnosticExtractor` selection (SPI-03 / SPI-16).
"""

import fnmatch
import importlib
import json
import logging
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.data.tool.manifest import (
    ToolCapabilityProvision,
    ToolManifest,
)
from chipcompiler.data.types import ToolName
from chipcompiler.diagnostics.core.model import ToolLoadError
from chipcompiler.runtime.spi.tool import (
    ProbeContext,
    ToolAdapter,
    ToolDiagnosticExtractor,
)

TOOLS_DIR = Path(__file__).resolve().parent
TOOL_INDEX_PATH = TOOLS_DIR / "tool-index.v1.json"
TRUSTED_ENTRYPOINT_PREFIX = "chipcompiler.tools."


@dataclass(frozen=True)
class ToolSpec:
    """Engine metadata for one registered tool."""

    module: str
    deferred: bool = False
    skip_dependency_check: bool = False
    closes_db_after_step: bool = False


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
    manifests: list[ToolManifest] = []
    for item in raw.get("tools", []):
        provisions = tuple(
            ToolCapabilityProvision(
                capability=str(p["capability"]),
                major=int(p["major"]),
                transport=p["transport"],
                result_protocol=p["result_protocol"],
                mode=p.get("mode"),
                backends=tuple(p.get("backends", ())),
                extractor=p.get("extractor"),
                fallback=p.get("fallback"),
            )
            for p in item.get("provides", ())
        )
        manifests.append(
            ToolManifest(
                schema_version=int(item.get("schema_version", 1)),
                tool_id=str(item["tool_id"]),
                distribution=str(item["distribution"]),
                ownership=item["ownership"],
                adapter_api=int(item.get("adapter_api", 1)),
                entry=str(item["entry"]),
                provides=provisions,
                deferred=bool(item.get("deferred", False)),
                skip_dependency_check=bool(item.get("skip_dependency_check", False)),
                db_lifetime=item.get("db_lifetime", "shared"),
                local_rules_path=item.get("local_rules_path"),
            )
        )
    return manifests


def _load_env_plugin_manifests() -> list[ToolManifest]:
    """Discover optional external plugin tool.toml manifests via ECOS_TOOL_PLUGIN_MANIFESTS
    (SPI-04).

    Automatically registers each valid plugin's package root (`<tool.toml>.parent.parent`) onto
    `chipcompiler.tools.__path__` so a fresh Worker process with ONLY `ECOS_TOOL_PLUGIN_MANIFESTS`
    set can discover, build, and execute `chipcompiler.tools.<plugin>` without manual path patching.
    """
    import chipcompiler.tools as tools_pkg

    raw = os.environ.get("ECOS_TOOL_PLUGIN_MANIFESTS", "").strip()
    if not raw:
        return []
    out: list[ToolManifest] = []
    for entry in raw.split(os.pathsep):
        p = Path(entry.strip())
        if not entry.strip() or not p.is_file():
            continue
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        manifest = ToolManifest.from_dict(data)
        plugin_root = str(p.resolve().parent.parent)
        if plugin_root not in tools_pkg.__path__:
            tools_pkg.__path__.append(plugin_root)
        out.append(manifest)
    return out


def list_tool_manifests(
    *,
    index_path: Path = TOOL_INDEX_PATH,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> tuple[ToolManifest, ...]:
    """Return all registered tool manifests from build-time index and plugin manifests."""
    merged: dict[str, ToolManifest] = {}
    for m in _load_index_raw(index_path):
        merged[m.tool_id] = m
    for m in _load_env_plugin_manifests():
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


def _assert_trusted_entrypoint(tool_id: str, entrypoint: str) -> tuple[str, str]:
    """Verify entrypoint belongs strictly to trusted packaged `chipcompiler.tools.` namespace
    (SPI-17).
    """
    if ":" not in entrypoint:
        raise ToolLoadError(
            tool_id,
            f"Malformed entrypoint '{entrypoint}' (missing ':')",
            code="tool.untrusted_entrypoint",
        )
    mod_name, attr_name = entrypoint.split(":", 1)
    if (
        not mod_name.startswith(TRUSTED_ENTRYPOINT_PREFIX)
        or ".." in mod_name
        or "/" in mod_name
        or "\\" in mod_name
        or not attr_name.isidentifier()
    ):
        raise ToolLoadError(
            tool_id,
            f"Refused untrusted tool entrypoint '{entrypoint}' "
            f"outside '{TRUSTED_ENTRYPOINT_PREFIX}'",
            code="tool.untrusted_entrypoint",
        )
    return mod_name, attr_name


def _import_symbol(tool_id: str, entrypoint: str) -> Any:
    mod_name, attr_name = _assert_trusted_entrypoint(tool_id, entrypoint)
    try:
        module = importlib.import_module(mod_name)
    except Exception as exc:
        raise ToolLoadError(
            tool_id,
            f"Could not import '{mod_name}': {exc}",
            code="tool.load_failed",
        ) from exc
    if not hasattr(module, attr_name):
        raise ToolLoadError(
            tool_id,
            f"Entrypoint symbol '{attr_name}' missing in '{mod_name}'",
            code="tool.load_failed",
        )
    return getattr(module, attr_name)


def load_tool_adapter(
    tool_id: str,
    *,
    check_dependency: bool = True,
    probe_context: ProbeContext | None = None,
    index_path: Path = TOOL_INDEX_PATH,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> ToolAdapter:
    """Resolve, instantiate, validate, and optionally probe a ToolAdapter.

    Always raises typed `ToolLoadError` on failure; NEVER returns None (SPI-04).
    """
    manifest = get_tool_manifest(tool_id, index_path=index_path, extra_manifests=extra_manifests)
    if manifest is None:
        raise ToolLoadError(tool_id, "Unknown tool_id in tool-index.v1.json", code="tool.unknown")

    factory = _import_symbol(tool_id, manifest.adapter_entrypoint)
    try:
        adapter = factory(manifest) if callable(factory) else factory
    except TypeError:
        adapter = factory()

    if not isinstance(adapter, ToolAdapter):
        raise ToolLoadError(
            tool_id,
            f"Loaded object {type(adapter).__name__} does not satisfy ToolAdapter protocol",
            code="tool.contract_mismatch",
        )

    if check_dependency and not manifest.skip_dependency_check:
        report = adapter.probe(probe_context or ProbeContext())
        if not report.available:
            raise ToolLoadError(
                tool_id,
                report.reason or "Tool binary or runtime dependency is unavailable",
                code="tool.dependency_missing",
            )
    return adapter


def resolve_extractor_for_version(
    extractors_by_pattern: Mapping[str, ToolDiagnosticExtractor],
    tool_version: str,
    *,
    default: ToolDiagnosticExtractor | None = None,
) -> ToolDiagnosticExtractor | None:
    """Select version-bound extractor matching *tool_version* without cross-version pollution
    (SPI-03/16).
    """
    for pattern, extractor in extractors_by_pattern.items():
        if pattern != "*" and fnmatch.fnmatch(tool_version, pattern):
            return extractor
    if "*" in extractors_by_pattern:
        return extractors_by_pattern["*"]
    return default


# ---------------------------------------------------------------------------
# Backwards-compatible table for existing engine flow callers (backed by tool-index.v1.json)
# ---------------------------------------------------------------------------


TOOLS: dict[ToolName, ToolSpec] = {
    ToolName.YOSYS: ToolSpec("yosys"),
    ToolName.ECC: ToolSpec("ecc"),
    ToolName.DREAMPLACE: ToolSpec("ecc_dreamplace", deferred=True),
    ToolName.SIZER: ToolSpec(
        "ecc_sizer",
        deferred=True,
        skip_dependency_check=True,
        closes_db_after_step=True,
    ),
    ToolName.KEPLER_FORMAL: ToolSpec("kepler_formal", skip_dependency_check=True),
    ToolName.KLAYOUT: ToolSpec(
        "klayout_tool",
        deferred=True,
        skip_dependency_check=True,
        closes_db_after_step=True,
    ),
}

FLOW_TOOLS = frozenset(TOOLS)
IMAGE_TOOLS = frozenset({ToolName.KLAYOUT})


def tool_spec(name: object) -> ToolSpec | None:
    try:
        return TOOLS[ToolName(name)]
    except ValueError:
        return None


def checks_dependency(name: object, *, requested: bool = True) -> bool:
    spec = tool_spec(name)
    return requested and not (spec is not None and spec.skip_dependency_check)


def _module_identity(
    name: object,
    *,
    extra_manifests: tuple[ToolManifest, ...] = (),
) -> tuple[str, ToolSpec] | None:
    spec = tool_spec(name)
    if spec is not None:
        return spec.module, spec
    if isinstance(name, str) and name.strip():
        manifest = get_tool_manifest(name.strip(), extra_manifests=extra_manifests)
        if manifest is not None:
            mod_name, _attr = _assert_trusted_entrypoint(
                manifest.tool_id, manifest.adapter_entrypoint
            )
            parts = mod_name.split(".")
            # e.g. chipcompiler.tools.<pkg>.adapter -> <pkg>
            if len(parts) >= 3 and parts[0] == "chipcompiler" and parts[1] == "tools":
                pkg = parts[2]
                return pkg, ToolSpec(
                    pkg,
                    deferred=manifest.deferred,
                    skip_dependency_check=manifest.skip_dependency_check,
                )
    return None


def load_tool(
    name: object,
    *,
    check_dependency: bool = True,
    strict: bool = False,
    extra_manifests: tuple[ToolManifest, ...] = (),
):
    """Import and validate the flow-step tool module for *name*.

    When `strict=True`, raises typed `ToolLoadError` instead of returning None (SPI-04).
    """
    from chipcompiler.runtime.spi.tool import ToolModule, tool_module_members

    identity = _module_identity(name, extra_manifests=extra_manifests)
    if identity is None:
        logging.error("EDA tool '%s': unknown tool name", name)
        if strict:
            raise ToolLoadError(str(name), "unknown tool name", code="tool.unknown")
        return None
    module_name, _spec = identity

    try:
        eda_module = importlib.import_module(f"chipcompiler.tools.{module_name}")
    except Exception as exc:
        logging.error("Error loading module %s: %s", name, exc)
        if strict:
            raise ToolLoadError(str(name), str(exc), code="tool.load_failed") from exc
        return None

    if not isinstance(eda_module, ToolModule):
        missing = [f for f in tool_module_members() if not hasattr(eda_module, f)]
        logging.error("EDA tool '%s': module loaded but missing interface: %s", name, missing)
        if strict:
            raise ToolLoadError(
                str(name), f"missing interface: {missing}", code="tool.contract_mismatch"
            )
        return None

    if check_dependency and not eda_module.is_eda_exist():
        logging.error(
            "EDA tool '%s': dependency check failed (is_eda_exist returned False)",
            name,
        )
        if strict:
            raise ToolLoadError(
                str(name),
                "dependency check failed (is_eda_exist returned False)",
                code="tool.dependency_missing",
            )
        return None

    return eda_module


def load_builder(name: object):
    identity = _module_identity(name)
    if identity is None:
        raise ImportError(f"unknown tool: {name!r}")
    module_name, _spec = identity
    return importlib.import_module(f"chipcompiler.tools.{module_name}.builder")
