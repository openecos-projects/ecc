"""Safe workspace tree copying with read-only hardlinks for completed upstream steps."""

import os
import shutil
import stat
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path

from chipcompiler.data.handshake.messages import UpstreamResponse
from chipcompiler.data.workspace.derive import DerivePlan
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.provenance import UPSTREAM_PROVENANCE_FILENAME
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.project.runtime_processes import is_run_history_file
from chipcompiler.storage.generation.lock import (
    HEAD_NAME,
    MANIFEST_NAME,
    STEP_LOCKS_DIR_NAME,
    STEP_STORE_LOCK_NAME,
)
from chipcompiler.storage.generation.metadata import ArtifactEntry, ArtifactManifest
from chipcompiler.storage.generation.tree import remove_workspace_tree
from chipcompiler.storage.ledger.locking import _FLOW_LOCK_NAME
from chipcompiler.utility import file_digest
from chipcompiler.utility.file import ensure_path_user_rw

remove_workspace_copy = remove_workspace_tree

_ALWAYS_COPY_TOP_DIRS = frozenset({"home", "config", "log"})
_MUTABLE_STEP_DIRS = frozenset({"log", "script"})
_ALWAYS_COPY_SUFFIXES = frozenset({".json", ".tcl", ".toml", ".yaml", ".yml", ".log"})
_STEP_TRANSIENT = {".staging", ".quarantine", STEP_STORE_LOCK_NAME}
STEP_GENERATION_ENTRIES = frozenset({".generations", "commit-pointer.json", *_STEP_TRANSIENT})
_RESET_ENTRIES = STEP_GENERATION_ENTRIES | {
    "output",
    "data",
    "feature",
    "analysis",
    "report",
    "log",
    "req.json",
    "rsp.json",
    "state.json",
}


def fork_copy_ignore(source: Path, plan: DerivePlan, outputs: Iterable[UpstreamResponse]):
    """Select only active, durable source state; never dereference proof symlinks."""
    active = {link.step_directory: link.attempt_id for link in outputs}

    def ignore(path: str, names: list[str]) -> list[str]:
        directory = Path(path)
        if directory == source:
            return [".agent", *plan.skip_dirs]
        parts = directory.relative_to(source).parts
        home = directory == source / "home"
        history = directory == source / "log"
        step = len(parts) == 1 and parts[0] != "origin"
        if step and parts[0] in plan.reset_dirs:
            return [
                name
                for name in names
                if name in _RESET_ENTRIES
                or name.endswith(".lock")
                or (name.startswith(".") and name.endswith(".tmp"))
            ]
        sealed = ".generations" in parts
        if any(
            (directory / name).is_symlink()
            for name in names
            if sealed
            or name == ".generations"
            or (home and name == UPSTREAM_PROVENANCE_FILENAME)
            or (history and name.endswith(".events.jsonl"))
        ):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Linked generation or lineage in {directory}"
            )
        if len(parts) == 2 and parts[1] == ".generations":
            # All dot entries here are source-private (pins, locks, seal/GC and uncertainty).
            generation = active.get(parts[0])
            return [
                name
                for name in names
                if name.startswith(".") or (generation and name not in (HEAD_NAME, generation))
            ]
        if history:
            return [name for name in names if is_run_history_file(name)]
        if home:
            exclude = {"replay-view.json", _FLOW_LOCK_NAME, STEP_LOCKS_DIR_NAME}
        elif step and parts[0] in plan.hardlink_dirs:
            # Rebuild mirrors only from the verified generation, not the source output tree.
            exclude = _STEP_TRANSIENT | {"output"} if parts[0] in active else _STEP_TRANSIENT
        else:
            return []
        return [
            name
            for name in names
            if name in exclude or (name.startswith(".") and name.endswith(".tmp"))
        ]

    return ignore


def _in_generation(parts: tuple[str, ...]) -> bool:
    return len(parts) >= 4 and parts[1] == ".generations" and not parts[2].startswith(".")


def _is_user_rw_regular(st: os.stat_result) -> bool:
    if not stat.S_ISREG(st.st_mode):
        return False
    mode = stat.S_IMODE(st.st_mode)
    return (mode & (stat.S_IRUSR | stat.S_IWUSR)) == (stat.S_IRUSR | stat.S_IWUSR)


def copy_workspace_tree(
    source: Path,
    staging: Path,
    *,
    hardlink_top_dirs: frozenset[str] = frozenset(),
    ignore: Callable[[str, list[str]], list[str]] | None = None,
) -> None:
    """Copy *source* into *staging*, hardlinking immutable upstream step artifacts.

    Mutable step trees, workspace controls and rewritable files are privately copied.
    Within generations only sealed payloads, never the manifest or Head, can be shared.
    Cross-device or permission failures fall back transparently to ``shutil.copy2``.
    """
    source_root = source.resolve()
    shareable = hardlink_top_dirs - _ALWAYS_COPY_TOP_DIRS

    @lru_cache(maxsize=1)
    def sealed_entries(generation: Path) -> dict[str, ArtifactEntry]:
        try:
            manifest = ArtifactManifest.from_file(generation / MANIFEST_NAME)
        except (OSError, ValueError, WorkspaceError) as exc:
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Invalid sealed generation manifest: {generation}"
            ) from exc
        return {entry.relative_path: entry for entry in manifest.files}

    def should_link(path: Path, parts: tuple[str, ...]) -> bool:
        if _in_generation(parts):
            try:
                st = path.lstat()
            except OSError:
                return False
            if (
                parts[0] not in shareable
                or parts[3:] == (MANIFEST_NAME,)
                or not _is_user_rw_regular(st)
            ):
                return False
            # A previous EXDEV copy has a different inode. Keep it private on
            # subsequent forks too, or neither store could safely retire it.
            generation = source_root.joinpath(*parts[:3])
            entry = sealed_entries(generation).get(path.relative_to(generation).as_posix())
            return entry is not None and (entry.dev, entry.ino) == (st.st_dev, st.st_ino)
        if parts[0] not in shareable or path.is_symlink():
            return False
        suffix = path.suffix.lower()
        if (
            parts[0] != "origin"
            and len(parts) >= 3
            and (parts[1] in _MUTABLE_STEP_DIRS or (parts[1] == "data" and suffix == ".v"))
        ):
            return False
        if suffix in _ALWAYS_COPY_SUFFIXES or not STEP_GENERATION_ENTRIES.isdisjoint(parts):
            return False
        # Fall back to an independent writable copy for legacy read-only source artifacts.
        try:
            st = path.lstat()
        except OSError:
            return False
        return _is_user_rw_regular(st)

    def copy_entry(src: str, dst: str) -> str:
        src_path = Path(src)
        parts = src_path.relative_to(source_root).parts
        if should_link(src_path, parts):
            try:
                os.link(src, dst)
                return dst
            except OSError:
                pass
        copied = shutil.copy2(src, dst)
        dst_path = Path(copied)
        dst_st = dst_path.lstat()
        if _in_generation(parts) and stat.S_ISREG(dst_st.st_mode):
            if parts[3:] != (MANIFEST_NAME,):
                generation = source_root.joinpath(*parts[:3])
                entry = sealed_entries(generation).get(src_path.relative_to(generation).as_posix())
                if entry is None or file_digest(dst_path) != (entry.sha256, entry.size_bytes):
                    raise WorkspaceLifecycleError(
                        "workspace_invalid",
                        f"Cannot verify corrupt or unlisted generation payload: {src_path}",
                    )
        ensure_path_user_rw(copied)
        return copied

    shutil.copytree(source_root, staging, ignore=ignore, copy_function=copy_entry)
    for directory, _children, _ in os.walk(staging):
        ensure_path_user_rw(directory, is_dir=True)
