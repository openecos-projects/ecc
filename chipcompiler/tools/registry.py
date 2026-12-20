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
import logging
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.tool.descriptors import FLOW_TOOLS as FLOW_TOOLS
from chipcompiler.data.tool.descriptors import IMAGE_TOOLS as IMAGE_TOOLS
from chipcompiler.data.tool.descriptors import TOOLS as TOOLS
from chipcompiler.data.tool.descriptors import checks_dependency as checks_dependency
from chipcompiler.data.tool.descriptors import tool_spec
from chipcompiler.data.tool.manifests import TOOL_INDEX_PATH, plugin_paths
from chipcompiler.data.tool.manifests import TOOLS_DIR as TOOLS_DIR
from chipcompiler.data.tool.manifests import get_tool_manifest as get_tool_manifest
from chipcompiler.data.tool.manifests import list_tool_manifests as list_tool_manifests
from chipcompiler.data.tool.manifests import (
    resolve_capability_providers as resolve_capability_providers,
)
from chipcompiler.data.tool.model import ToolCapabilityProvision as ToolCapabilityProvision
from chipcompiler.data.tool.model import ToolManifest, ToolSpec
from chipcompiler.diagnostics.core.model import ToolLoadError
from chipcompiler.runtime.spi.tool import (
    ProbeContext,
    ToolAdapter,
    ToolDiagnosticExtractor,
)

TRUSTED_ENTRYPOINT_PREFIX = "chipcompiler.tools."


def _activate_plugins() -> None:
    """Expose external packages to a fresh worker only when loading executable code."""
    search_path = sys.modules[__name__.rpartition(".")[0]].__path__
    for path in plugin_paths():
        root = str(path.resolve().parent.parent)
        if root not in search_path:
            search_path.append(root)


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
    _activate_plugins()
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
    _activate_plugins()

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
    _activate_plugins()
    return importlib.import_module(f"chipcompiler.tools.{module_name}.builder")
