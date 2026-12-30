"""Canonical path-rewriting helpers for staged Workspace trees."""

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chipcompiler.data.workspace.provenance import UPSTREAM_PROVENANCE_FILENAME

if TYPE_CHECKING:
    from chipcompiler.data.flow.document import FlowStepEntry
    from chipcompiler.data.workspace.models import Workspace

_TCL_SCRIPT_PATTERNS = ("*/data/*.tcl", "*/script/*.tcl")


def relocate_input(path: Path | None, source: Path, target: Path) -> Path | None:
    if path is None or not path.is_relative_to(source):
        return path
    return target / path.relative_to(source)


def replace_path_prefix(value: str, source: str, target: str) -> str:
    """Replace leading *source* prefix with *target* in a single path string."""
    if value == source or value.startswith(f"{source}/"):
        return target + value[len(source) :]
    return value


def _rewrite_json_value(value: Any, relocate: Callable[[str], str]) -> Any:
    """Apply *relocate* to every string leaf in a JSON-compatible structure."""
    if isinstance(value, str):
        return relocate(value)
    if isinstance(value, list):
        return [_rewrite_json_value(item, relocate) for item in value]
    if isinstance(value, dict):
        return {key: _rewrite_json_value(item, relocate) for key, item in value.items()}
    return value


def _is_skipped(relative: Path, skip_paths: frozenset[Path]) -> bool:
    return relative in skip_paths or any(parent in skip_paths for parent in relative.parents)


def _workspace_json_paths(root: Path) -> Iterator[Path]:
    for directory, children, files in os.walk(root):
        path = Path(directory)
        if ".generations" in children:
            # The verified response reader projects inherited paths in memory.
            # Sealed generations retain their original provenance and manifest digests.
            children.remove(".generations")
        if path.parts[-2:] == ("output", "geometry") and "replay" in children:
            # Replay packages contain hashes and absolute provenance from the source run.
            children.remove("replay")
        for name in files:
            if name.endswith(".json"):
                if path == root / "home" and name == UPSTREAM_PROVENANCE_FILENAME:
                    # Provenance records the immutable source workspace reference and digests.
                    continue
                yield path / name


def rewrite_workspace_json_paths(
    root: Path,
    relocate: Callable[[str], str],
    *,
    skip_paths: frozenset[Path] = frozenset(),
    inherited_steps: frozenset[str] = frozenset(),
) -> set[Path]:
    """Relocate staged paths without changing the age of inherited observations."""
    from chipcompiler.utility import json_write

    changed: set[Path] = set()
    for path in _workspace_json_paths(root):
        relative = path.relative_to(root)
        if _is_skipped(relative, skip_paths):
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rewritten = _rewrite_json_value(value, relocate)
        if rewritten != value:
            # A path-only relocation is neither a new request nor a new
            # measurement. Preserve both sides of the freshness check, even
            # for stale evidence. Step JSON is privately copied, never linked.
            before = path.stat() if relative.parts[0] in inherited_steps else None
            if not json_write(path, rewritten):
                raise OSError(f"Failed to rewrite staged Workspace path: {path}")
            if before:
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns), follow_symlinks=False)
            changed.add(relative)
    return changed


def relocate_inherited_lec_results(
    staging: Path, target: Path, records: list["FlowStepEntry"], prior: dict[str, Any] | None
) -> None:
    """A re-fork streams fresh result mirrors naming the original, not immediate, parent."""
    from chipcompiler.data.signoff.lineage import inherited_directory
    from chipcompiler.data.types import LEC_STEP_TOOLS

    if not prior:
        return
    for row in records:
        if row["tool"] not in LEC_STEP_TOOLS:
            continue
        output = staging / row["directory"] / "output"
        if not output.is_dir():
            continue
        producer = inherited_directory(
            prior,
            records,
            step=row["name"],
            directory=row["directory"],
            generation_id=row.get("active_generation_id"),
            manifest_sha256=row.get("manifest_sha256"),
        )
        if producer is not None:
            rewrite_workspace_json_paths(
                output,
                lambda value, root=str(producer.parent): replace_path_prefix(
                    value, root, str(target)
                ),
            )


def rewrite_workspace_tcl_paths(
    root: Path,
    rewrite_text: Callable[[str], str],
    *,
    skip_paths: frozenset[Path] = frozenset(),
) -> set[Path]:
    """Rewrite path references in generated step Tcl scripts."""
    from chipcompiler.utility.file import write_text_atomic

    changed: set[Path] = set()
    for pattern in _TCL_SCRIPT_PATTERNS:
        for path in root.glob(pattern):
            relative = path.relative_to(root)
            if _is_skipped(relative, skip_paths):
                continue
            original = path.read_text(encoding="utf-8")
            updated = rewrite_text(original)
            if updated != original:
                write_text_atomic(path, updated)
                changed.add(relative)
    return changed


def rewrite_lec_config_paths(
    root: Path, relocate: Callable[[str], str], *, skip_paths: frozenset[Path] = frozenset()
) -> set[Path]:
    """Relocate generated Kepler configs without changing YAML scalar boundaries."""
    import yaml

    from chipcompiler.tools.kepler_formal.builder import LEC_CONFIG_HEADER
    from chipcompiler.utility.file import write_text_atomic

    changed: set[Path] = set()
    for path in root.glob("*/script/lec_config.yaml"):
        relative = path.relative_to(root)
        if _is_skipped(relative, skip_paths):
            continue
        text = path.read_text(encoding="utf-8")
        if not text.startswith(LEC_CONFIG_HEADER):
            continue
        value = yaml.safe_load(text)
        rewritten = _rewrite_json_value(value, relocate)
        if rewritten != value:
            body = yaml.safe_dump(rewritten, default_flow_style=False, sort_keys=False)
            write_text_atomic(path, LEC_CONFIG_HEADER + body)
            changed.add(relative)
    return changed


def finalize_staged_workspace_configs(workspace: "Workspace", target_root: Path) -> None:
    """Record generated configs with their published paths before carrying over edits."""
    from chipcompiler.data.workspace.config_manifest import record_derived_config

    source_root = workspace.directory
    source = str(source_root)
    target = str(target_root)
    rewrite_workspace_json_paths(
        source_root / "config",
        lambda item: replace_path_prefix(item, source, target),
    )
    if not record_derived_config(workspace):
        raise OSError(f"Failed to record derived Workspace configuration: {source_root}")


def relocate_staged_workspace_metadata(source_root: Path, target_root: Path) -> None:
    """Relocate the rest of the tree after its configs and snapshot are complete."""
    source = str(source_root)
    target = str(target_root)

    def relocate(item: str) -> str:
        return replace_path_prefix(item, source, target)

    rewrite_workspace_json_paths(
        source_root,
        relocate,
        skip_paths=frozenset({Path("config")}),
    )
    rewrite_lec_config_paths(source_root, relocate)
    rewrite_workspace_tcl_paths(
        source_root,
        lambda text: text.replace(f"{source}/", f"{target}/"),
    )
