#!/usr/bin/env python

"""Manifest write, mutation, and registration operations for the CLI.

All ``project.json`` writes go through one read-modify-write helper so
status write-back and workspace entry-append share the same atomicity
story. Loading and normalization live in
chipcompiler.project.manifest; this module imports from it, never
the reverse.

Like manifest.py, this module sits on the CLI startup path (imported by
run dispatch): keep module-level imports cheap — no
chipcompiler.data imports here.
"""

import json
import logging
import os
import tempfile
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME
from chipcompiler.project.manifest import (
    MANIFEST_FILENAME,
    PRESET_MANIFEST_RANGE,
    ManifestError,
    _slugify,
    base_design_from_config,
    is_manifest_flow_step,
)
from chipcompiler.project.retention import (
    clear_workspace_unregistration,
    is_intentionally_unregistered,
)

logger = logging.getLogger(__name__)

DEFAULT_OBJECTIVES = {
    "primary": "timing",
    "directions": {
        "wns": "maximize",
        "tns": "maximize",
        "area": "minimize",
        "drc_count": "minimize",
        "lvs_count": "minimize",
        "power": "minimize",
    },
}


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def manifest_workspace_entry(
    workspace_id: str,
    *,
    name: str,
    workspace_path: str,
    start_step: str,
    end_step: str,
    status: str,
    now: str,
    skip_steps: list[str] | None = None,
) -> dict:
    """One complete schema-v1 workspaces[] entry, every field materialized.

    The single builder for generated manifests and registered workspaces,
    so every writer emits the same object shape.
    ``skip_steps`` is materialized only when the workspace carries a
    declared policy (an explicit empty list stays []).
    """
    entry = {
        "workspace_id": workspace_id,
        "name": name,
        "workspace_path": workspace_path,
        "source_workspace_id": None,
        "branch_from": None,
        "start_step": start_step,
        "end_step": end_step,
        "status": status,
        "created_at": now,
        "updated_at": now,
        "metrics_summary": {},
        "step_metrics": {},
    }
    if skip_steps is not None:
        entry["skip_steps"] = list(skip_steps)
    return entry


def build_manifest_document(
    project_dir: str,
    *,
    design_name: str,
    base_design: dict,
    workspace_id: str,
    workspace_path: str,
    start_step: str,
    end_step: str,
    status: str = "running",
    skip_steps: list[str] | None = None,
) -> dict:
    """Assemble a schema-v1 manifest for a virgin project's first run."""
    now = now_iso()
    document = build_project_document(
        project_dir,
        design_name=design_name,
        base_design=base_design,
        now=now,
    )
    document["workspaces"] = [
        manifest_workspace_entry(
            workspace_id,
            name=design_name,
            workspace_path=workspace_path,
            start_step=start_step,
            end_step=end_step,
            status=status,
            now=now,
            skip_steps=skip_steps,
        )
    ]
    document["qor_baseline"] = {
        "workspace_id": workspace_id,
        "reason": "Default project QoR baseline",
    }
    return document


def build_project_document(
    project_dir: str,
    *,
    design_name: str,
    base_design: dict,
    name: str | None = None,
    now: str | None = None,
    mpc: dict | None = None,
) -> dict[str, Any]:
    """Assemble a schema-v1 Project Manifest without a Workspace."""
    timestamp = now or now_iso()
    project_name = name or os.path.basename(os.path.normpath(project_dir)) or "project"
    return {
        "schema_version": 1,
        "project_id": f"proj_{_slugify(project_name)}_{uuid.uuid4().hex[:12]}",
        "name": project_name,
        "design_name": design_name,
        "description": "",
        "root_path": project_dir,
        "created_at": timestamp,
        "updated_at": timestamp,
        "base_design": {
            **{key: value for key, value in base_design.items() if key != "parameters" and value},
            "rtl_list": [
                item for item in base_design.get("rtl_list") or [] if isinstance(item, str)
            ],
        },
        "objectives": json.loads(json.dumps(DEFAULT_OBJECTIVES)),
        "workspaces": [],
        "mpc": deepcopy(mpc),
        "best_workspace": None,
        "qor_baseline": None,
    }


def write_manifest_if_absent(project_dir: str, document: dict) -> bool:
    """Write the manifest only when it does not exist (virgin generation race).

    Fully written and fsynced at a temp path, then linked into place:
    readers never see a partial file, and a concurrent creator wins the
    link — ours is discarded and the caller continues read-only.
    """
    path = os.path.join(project_dir, MANIFEST_FILENAME)
    content = json.dumps(document, indent=2) + "\n"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            dir=project_dir,
            delete=False,
            prefix=f".{MANIFEST_FILENAME}.",
            suffix=".tmp",
            encoding="utf-8",
        ) as f:
            tmp_path = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        # Mode stays the tempfile default (0600), matching json_write's
        # convention for newly created state files.
        os.link(tmp_path, path)
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        logger.warning("manifest write failed: %s: %s", path, exc)
        return False
    finally:
        if tmp_path is not None:
            Path(tmp_path).unlink(missing_ok=True)


def _read_manifest_document(path: str, *, dir_fd: int | None = None):
    try:
        if dir_fd is None:
            with open(path, encoding="utf-8") as f:
                document = json.load(f)
        else:
            fd = os.open(os.path.basename(path), os.O_RDONLY, dir_fd=dir_fd)
            with os.fdopen(fd, encoding="utf-8") as f:
                document = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return document if isinstance(document, dict) else None


def update_manifest(project_dir: str | Path, mutator, *, blocking: bool = True) -> bool:
    """Read-modify-write the manifest atomically (locked re-read + patch + replace).

    The whole read-modify-replace runs under ``.manifest.lock`` (flock):
    two cooperating writers can no longer both complete the fresh read
    before either replaces, so neither loses the other's update. The
    mutator receives the parsed document and edits it in place. When an
    unrelated change lands between the read and the write, the mutator is
    re-applied to the freshest document instead of overwriting the change.
    Project-level fields (including updated_at) are owned by the mutator.
    Returns False (with a warning) when the manifest is missing, unreadable,
    the lock cannot be taken, or the write fails. In nonblocking mode a busy
    lock raises BlockingIOError so callers can report contention separately.
    """
    path = os.path.join(project_dir, MANIFEST_FILENAME)
    try:
        with manifest_lock(project_dir, blocking=blocking) as root_fd:
            return update_manifest_locked(project_dir, mutator, dir_fd=root_fd)
    except OSError as exc:
        if not blocking and isinstance(exc, BlockingIOError):
            raise
        # An untakeable lock (e.g. a directory at the lock path) degrades
        # like any write failure: a warning, never an uncaught exception —
        # registration callers rely on False to roll back.
        logger.warning("manifest update failed: %s: %s", path, exc)
        return False


_transaction_root: ContextVar[tuple[int, int] | None] = ContextVar(
    "manifest_transaction", default=None
)


@contextmanager
def manifest_lock(
    project_dir: str | Path,
    *,
    blocking: bool = True,
    dir_fd: int | None = None,
    transaction: bool = False,
):
    """A transaction allows its existing mutation handlers to reuse this exclusive lock."""
    from chipcompiler.project.import_journal import recover_incomplete_import_locked
    from chipcompiler.project.locking import flock_file, is_project_lock_held, track_project_lock

    owned_root_fd: int | None = None
    root_fd = dir_fd
    if root_fd is None:
        owned_root_fd = os.open(str(project_dir), os.O_RDONLY | os.O_DIRECTORY)
        root_fd = owned_root_fd
    try:
        root_st = os.fstat(root_fd)
        root_id = (root_st.st_dev, root_st.st_ino)
        if _transaction_root.get() == root_id and is_project_lock_held(root_id):
            yield root_fd
            return
        with flock_file(
            MANIFEST_LOCK_FILENAME,
            exclusive=True,
            blocking=blocking,
            dir_fd=root_fd,
        ):
            recover_incomplete_import_locked(root_fd)
            with track_project_lock(root_id):
                token = _transaction_root.set(root_id) if transaction else None
                try:
                    yield root_fd
                finally:
                    if token is not None:
                        _transaction_root.reset(token)
    finally:
        if owned_root_fd is not None:
            with suppress(OSError):
                os.close(owned_root_fd)


def update_manifest_locked(project_dir: str | Path, mutator, *, dir_fd: int | None = None) -> bool:
    """Apply a manifest mutation while the caller owns ``manifest_lock``."""
    path = os.path.join(str(project_dir), MANIFEST_FILENAME)
    return _update_manifest_locked(path, mutator, dir_fd=dir_fd)


def _update_manifest_locked(path: str, mutator, *, dir_fd: int | None = None) -> bool:
    base = _read_manifest_document(path, dir_fd=dir_fd)
    if base is None:
        logger.warning("manifest update skipped (unreadable): %s", path)
        return False

    document = deepcopy(base)
    mutator(document)

    fresh = _read_manifest_document(path, dir_fd=dir_fd)
    if fresh is not None and fresh != base:
        # An unrelated edit landed after our read: re-apply the mutator to
        # the freshest document so the interleaved change survives.
        document = fresh
        mutator(document)

    target = Path(path)
    if dir_fd is not None:
        return _write_manifest_in_dir(path, target.name, document, dir_fd)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            dir=target.parent,
            delete=False,
            prefix=f".{target.name}.",
            suffix=".tmp",
            encoding="utf-8",
        ) as f:
            tmp_path = Path(f.name)
            json.dump(document, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        # Preserve the existing manifest's permissions: mkstemp's 0600 must
        # not silently narrow a shared project.json.
        if target.exists():
            os.chmod(tmp_path, target.stat().st_mode & 0o7777)
        os.replace(tmp_path, target)
        return True
    except OSError as exc:
        logger.warning("manifest update failed: %s: %s", path, exc)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _write_manifest_in_dir(path: str, leaf_name: str, document: dict, dir_fd: int) -> bool:
    """Atomically write *document* into *leaf_name* strictly inside pinned *dir_fd*."""
    import uuid
    from contextlib import suppress

    tmp_name: str | None = None
    try:
        tmp_fd: int | None = None
        for _ in range(128):
            candidate = f".{leaf_name}.{uuid.uuid4().hex}.tmp"
            try:
                tmp_fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
                tmp_name = candidate
                break
            except FileExistsError:
                continue
        if tmp_fd is None or tmp_name is None:
            raise OSError(f"unable to allocate temp manifest file for {path}")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(document, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            with suppress(FileNotFoundError):
                os.fchmod(f.fileno(), os.stat(leaf_name, dir_fd=dir_fd).st_mode & 0o7777)
        os.replace(tmp_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return True
    except OSError as exc:
        logger.warning("manifest update failed: %s: %s", path, exc)
        if tmp_name is not None:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        return False
    except BaseException:
        if tmp_name is not None:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        raise


def write_back_workspace_status(project_dir: str, workspace_id: str, status: str) -> bool:
    """Update one workspace entry's status (and updated_at) after a run."""

    def mutate(document: dict) -> None:
        for entry in document.get("workspaces", []):
            if isinstance(entry, dict) and entry.get("workspace_id") == workspace_id:
                entry["status"] = status
                entry["updated_at"] = now_iso()

    return update_manifest(project_dir, mutate)


def remove_workspace_registration(project_dir: str, workspace_id: str) -> bool:
    """Roll back a pre-registration: drop the freshly added entry.

    Used when an overwrite run against an undeclared workspace fails before
    the replacement is constructed: the restored previous workspace must not
    be shadowed by a stale ``not_started`` entry this invocation created.
    """

    def mutate(document: dict) -> None:
        workspaces = document.get("workspaces")
        if isinstance(workspaces, list):
            document["workspaces"] = [
                entry
                for entry in workspaces
                if not (isinstance(entry, dict) and entry.get("workspace_id") == workspace_id)
            ]
            document["updated_at"] = now_iso()

    return update_manifest(project_dir, mutate)


def manifest_range_for_steps(start: str, end: str) -> tuple[str, str]:
    """The GUI manifest range for a pair of flow step spellings."""
    steps = (str(start), str(end))
    for step in steps:
        if not is_manifest_flow_step(step):
            raise ManifestError(f"unknown workspace flow step: {step!r}")
    return steps


def manifest_range_for_flow(cfg, flow_config: dict | None) -> tuple[str, str]:
    """Return the GUI manifest range for a workspace's effective target.

    A preset target starts at the first step its declared skip policy keeps,
    so a skipped first step (entering from a netlist) never bounds the range;
    the preset's final step cannot be skipped and always ends it.
    """
    if isinstance(flow_config, dict) and flow_config.get("start_step"):
        return manifest_range_for_steps(
            flow_config["start_step"], flow_config.get("end_step") or flow_config["start_step"]
        )
    preset_range = PRESET_MANIFEST_RANGE.get(cfg.flow_preset, PRESET_MANIFEST_RANGE["rtl2gds"])
    if not (
        cfg.flow_preset in PRESET_MANIFEST_RANGE
        and isinstance(flow_config, dict)
        and "skip_steps" in flow_config
    ):
        return preset_range
    from chipcompiler.data.flow.plan import preset_chain
    from chipcompiler.rtl2gds import resolve_skip_steps

    try:
        skipped = set(resolve_skip_steps(flow_config))
    except ValueError as exc:
        raise ManifestError(str(exc)) from None
    first = next(
        (name for name, _tool in preset_chain(cfg.flow_preset) if name not in skipped), None
    )
    return (first or preset_range[0], preset_range[1])


def check_workspace_registration(
    project: Path, workspaces: list, workspace_id: str, target: Path
) -> tuple[str, dict | None]:
    """Check canonical paths in the current manifest while its writer holds the lock."""
    conflict = "registered"
    for entry in workspaces:
        if not isinstance(entry, dict):
            continue
        declared_path = entry.get("workspace_path")
        if not isinstance(declared_path, str) or not declared_path:
            return "failed", None
        existing = (project / declared_path).resolve()
        if entry.get("workspace_id") == workspace_id:
            if existing == target:
                return "existing", entry
            conflict = "conflict_id"
        elif conflict != "conflict_id" and (
            target.is_relative_to(existing) or existing.is_relative_to(target)
        ):
            conflict = "conflict_path"
    return conflict, None


def append_workspace_entry(
    project_dir: str,
    *,
    workspace_id: str,
    name: str,
    workspace_path: str,
    start_step: str,
    end_step: str,
    status: str,
    now: str | None = None,
    skip_steps: list[str] | None = None,
    blocking: bool = True,
    automatic: bool = False,
) -> str:
    """Atomically append one workspace entry to an existing manifest.

    Returns ``registered``, ``existing``, ``conflict_id``, ``conflict_path``,
    ``unregistered``, or ``failed``. ``conflict_id``/``conflict_path`` distinguish whether the
    workspace id matched or the canonical path overlapped a different entry.
    """
    timestamp = now or now_iso()
    outcome = "registered"
    project = Path(project_dir).resolve()
    target = (project / workspace_path).resolve()

    def mutate(document: dict) -> None:
        nonlocal outcome
        workspaces = document.get("workspaces")
        if not isinstance(workspaces, list):
            outcome = "failed"
            return
        outcome, entry = check_workspace_registration(project, workspaces, workspace_id, target)
        if entry is not None:
            # Re-converge derived fields for an idempotent registration.
            from chipcompiler.project.manifest_refresh import (
                apply_derived_fields,
                derive_workspace_fields,
            )

            if apply_derived_fields(entry, derive_workspace_fields(target)):
                entry["updated_at"] = timestamp
                document["updated_at"] = timestamp
        if outcome != "registered":
            return
        if automatic and is_intentionally_unregistered(document, target):
            outcome = "unregistered"
            return
        clear_workspace_unregistration(document, target)
        workspaces.append(
            manifest_workspace_entry(
                workspace_id,
                name=name,
                workspace_path=workspace_path,
                start_step=start_step,
                end_step=end_step,
                status=status,
                now=timestamp,
                skip_steps=skip_steps,
            )
        )
        document["updated_at"] = timestamp

    if not update_manifest(project_dir, mutate, blocking=blocking):
        return "failed"
    return outcome


def pre_register_workspace(
    project_dir: str,
    *,
    cfg,
    pdk_root: str,
    workspace_id: str,
    workspace_path: str,
    flow_config: dict | None,
    status: str = "not_started",
    blocking: bool = True,
) -> str:
    """Atomically register a fresh managed workspace before filesystem creation.

    Returns ``registered``, ``existing``, ``conflict_id``, ``conflict_path``,
    or ``failed``. A workspace entry intentionally contains no input snapshot:
    copied files and the workspace config are the reproducibility boundary.
    """
    try:
        start_step, end_step = manifest_range_for_flow(cfg, flow_config)
    except ManifestError:
        return "failed"
    # A declared skip policy is materialized on the entry (declared
    # spelling preserved); an undeclared policy stays absent so the code
    # default keeps applying on later reads.
    declared_skip = (
        flow_config.get("skip_steps")
        if isinstance(flow_config, dict) and "skip_steps" in flow_config
        else None
    )
    now = now_iso()
    manifest_path = os.path.join(project_dir, MANIFEST_FILENAME)
    if not os.path.lexists(manifest_path):
        document = build_manifest_document(
            project_dir,
            design_name=cfg.design_name,
            base_design=base_design_from_config(cfg, pdk_root),
            workspace_id=workspace_id,
            workspace_path=workspace_path,
            start_step=start_step,
            end_step=end_step,
            status=status,
            skip_steps=list(declared_skip) if declared_skip is not None else None,
        )
        try:
            with manifest_lock(project_dir, blocking=blocking):
                if write_manifest_if_absent(project_dir, document):
                    return "registered"
        except OSError as exc:
            if not blocking and isinstance(exc, BlockingIOError):
                raise
            logger.warning("manifest registration failed: %s: %s", manifest_path, exc)
            return "failed"
        # A concurrent creator won the link race: fall through and apply the
        # same registration mutation under the manifest lock instead of
        # aborting this run. A genuine I/O failure fails again below.

    return append_workspace_entry(
        project_dir,
        workspace_id=workspace_id,
        name=cfg.design_name,
        workspace_path=workspace_path,
        start_step=start_step,
        end_step=end_step,
        status=status,
        now=now,
        skip_steps=list(declared_skip) if declared_skip is not None else None,
        blocking=blocking,
    )
