"""Reachability GC, strict ledger pointer parsing, and private GC quarantine (R15-01/R15-03).

Extracted from ``chipcompiler.engine.storage.commit`` to keep storage modules cohesive and < 700 L.
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, cast

from chipcompiler.data.flow.build import FLOW_JSON_SCHEMA_VERSION
from chipcompiler.data.step.generation_lock import (
    rmtree_in_dir_fd,
    snapshot_tree_inodes,
    validate_single_component,
    verify_dir_fd_identity,
)
from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactManifest,
    verify_generation_head_and_manifest,
)
from chipcompiler.data.step.results import validate_generation_pointer
from chipcompiler.data.types import StateEnum
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError

if TYPE_CHECKING:
    from chipcompiler.engine.storage.generations import GenerationStore

_STEP_STATES = frozenset(state.value for state in StateEnum)
_REQUIRED_FLOW_STEP_FIELDS = ("name", "tool", "state", "directory", "category")


def _read_json_nofollow(path: Path) -> object | None:
    """Parse JSON file without following symlinks; return None on symlink/I/O/parse errors."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def _ledger_referenced_generations(step_dir: Path, step_id: str) -> set[str] | None:
    """Return generation IDs referenced by committed ``home/flow.json`` or ``state.json``.

    Strictly validates ledger structure, schema version, step records, and indivisible
    ``(active_generation_id, manifest_sha256)`` pairs. Returns ``None`` on any unreadable,
    symlinked, malformed, or ambiguous ledger document so GC suspends deletion (R14-F03 / R15-03).
    """
    refs: set[str] = set()
    flow_path = step_dir.parent / "home" / "flow.json"
    if flow_path.is_symlink():
        return None
    if flow_path.exists():
        raw_doc = _read_json_nofollow(flow_path)
        if not isinstance(raw_doc, dict):
            return None
        doc = cast("dict[str, object]", raw_doc)
        has_schema = "schema_version" in doc
        if has_schema and doc.get("schema_version") != FLOW_JSON_SCHEMA_VERSION:
            return None
        if "steps" not in doc:
            return None
        steps = doc.get("steps")
        if not isinstance(steps, list):
            return None
        for raw_rec in steps:
            if not isinstance(raw_rec, dict):
                return None
            rec = cast("dict[str, object]", raw_rec)
            if has_schema:
                for field in _REQUIRED_FLOW_STEP_FIELDS:
                    val = rec.get(field)
                    if not isinstance(val, str) or not val.strip():
                        return None
                if rec["state"] not in _STEP_STATES:
                    return None
            name = rec.get("name")
            if not isinstance(name, str) or not name.strip():
                return None
            if "tool" in rec and (not isinstance(rec["tool"], str) or not rec["tool"].strip()):
                return None
            if "category" in rec and (
                not isinstance(rec["category"], str) or not rec["category"].strip()
            ):
                return None
            if "state" in rec and (
                not isinstance(rec["state"], str) or rec["state"] not in _STEP_STATES
            ):
                return None
            rec_dir = rec.get("directory")
            if "directory" in rec:
                if not isinstance(rec_dir, str) or not rec_dir.strip():
                    return None
                try:
                    validate_single_component(rec_dir, label="step directory")
                except WorkspaceError:
                    return None
            try:
                gid, _sha = validate_generation_pointer(rec, step_name=name)
            except WorkspaceError:
                return None
            if gid is not None:
                try:
                    validate_single_component(
                        gid,
                        label="active_generation_id",
                        forbid_dot_prefix=True,
                        forbidden_names=(HEAD_NAME,),
                    )
                except WorkspaceError:
                    return None
            if rec_dir == step_dir.name and name != step_id:
                return None
            if rec_dir is not None and rec_dir != step_dir.name and name == step_id:
                return None
            if (rec_dir == step_dir.name or (rec_dir is None and name == step_id)) and (
                gid is not None
            ):
                refs.add(gid)

    state_path = step_dir / "state.json"
    if state_path.is_symlink():
        return None
    if state_path.exists():
        raw_sdoc = _read_json_nofollow(state_path)
        if not isinstance(raw_sdoc, dict):
            return None
        sdoc = cast("dict[str, object]", raw_sdoc)
        if sdoc.get("schema_version") != 1:
            return None
        s_step = sdoc.get("step")
        if not isinstance(s_step, str) or not s_step.strip() or s_step != step_id:
            return None
        if "state" in sdoc and (
            not isinstance(sdoc["state"], str) or sdoc["state"] not in _STEP_STATES
        ):
            return None
        try:
            sgid, _ssha = validate_generation_pointer(sdoc, step_name=step_id)
        except WorkspaceError:
            return None
        if sgid is not None:
            try:
                validate_single_component(
                    sgid,
                    label="active_generation_id",
                    forbid_dot_prefix=True,
                    forbidden_names=(HEAD_NAME,),
                )
            except WorkspaceError:
                return None
            refs.add(sgid)
    return refs


def _verify_protected_roots_intact(
    gen_fd: int,
    protected_root_ids: Mapping[str, tuple[int, int]],
) -> None:
    """Confirm every protected generation root still exists in ``gen_fd`` with unchanged inode."""
    for pg_id, expected_id in protected_root_ids.items():
        try:
            st = os.lstat(pg_id, dir_fd=gen_fd)
        except FileNotFoundError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Protected generation '{pg_id}' vanished during GC.",
                category="concurrency",
            ) from exc
        if (
            stat.S_ISLNK(st.st_mode)
            or not stat.S_ISDIR(st.st_mode)
            or (st.st_dev, st.st_ino) != expected_id
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Protected generation '{pg_id}' identity changed during GC.",
                category="concurrency",
            )


def _validate_quarantined_candidate(
    q_fd: int,
    q_path: Path,
    gen_id: str,
    step_id: str,
    expected_target_id: tuple[int, int],
    protected_inode_ids: AbstractSet[tuple[int, int]],
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Verify a quarantined GC candidate contains no protected inodes, nested manifests, symlinks,
    shared hardlinks, or manifest mismatches before unlinking any entry (R15-01).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cand_fd = os.open(gen_id, dir_flags, dir_fd=q_fd)
    try:
        cst = os.fstat(cand_fd)
        if (cst.st_dev, cst.st_ino) != expected_target_id:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Quarantined candidate '{gen_id}' root inode diverged.",
                category="concurrency",
            )
    finally:
        os.close(cand_fd)

    subtree_ids = snapshot_tree_inodes(q_fd, gen_id, error_cls=GenerationCommitError)
    if set(subtree_ids.values()) & protected_inode_ids:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Candidate generation '{gen_id}' contains a protected inode; aborting GC.",
            category="concurrency",
        )
    for rel in subtree_ids:
        if len(rel) > 1 and rel[-1] == MANIFEST_NAME:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' contains nested manifest '{'/'.join(rel)}'.",
                category="concurrency",
            )

    cand_dir = q_path / gen_id
    observed_files: dict[tuple[str, ...], os.stat_result] = {}
    for rel in subtree_ids:
        if not rel:
            continue
        ep = cand_dir.joinpath(*rel)
        est = ep.lstat()
        if stat.S_ISLNK(est.st_mode):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' contains symlink '{'/'.join(rel)}'.",
                category="concurrency",
            )
        if stat.S_ISDIR(est.st_mode):
            continue
        if not stat.S_ISREG(est.st_mode) or est.st_nlink > 1:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' contains shared/non-regular file "
                f"'{('/'.join(rel))}'.",
                category="concurrency",
            )
        observed_files[rel] = est

    if (MANIFEST_NAME,) in observed_files:
        manifest_path = cand_dir / MANIFEST_NAME
        try:
            cand_manifest = ArtifactManifest.from_file(manifest_path)
        except WorkspaceError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' manifest failed validation: {exc}",
                category="concurrency",
            ) from exc
        if cand_manifest.attempt_id != gen_id or cand_manifest.step_id != step_id:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' manifest claims "
                f"({cand_manifest.step_id!r}, {cand_manifest.attempt_id!r}); aborting GC.",
                category="concurrency",
            )
        expected_map = {tuple(item.relative_path.split("/")): item for item in cand_manifest.files}
        non_manifest_files = {k: v for k, v in observed_files.items() if k != (MANIFEST_NAME,)}
        if set(non_manifest_files.keys()) != set(expected_map.keys()):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' file set diverged from its manifest.",
                category="concurrency",
            )
        for rel, entry in expected_map.items():
            est = non_manifest_files[rel]
            if (
                entry.dev is not None
                and entry.ino is not None
                and (est.st_dev, est.st_ino) != (entry.dev, entry.ino)
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Candidate artifact '{entry.relative_path}' inode diverged before GC.",
                    category="concurrency",
                )
    return subtree_ids


def collect_garbage_locked(store: GenerationStore, gen_fd: int) -> tuple[list[str], list[str]]:
    """3-class reachability GC anchored to locked ``gen_fd``, independent protected-tree
    verification, private ``0o700`` candidate quarantine, and strict ledger reachability
    (F02 / R12-02 / R13-01 / R14-F01 / R14-F03 / R15-01 / R15-03).
    """
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    candidates: list[tuple[str, tuple[int, int]]] = []
    for entry_name in sorted(os.listdir(gen_fd)):
        if entry_name.startswith("."):
            continue
        try:
            entry_st = os.lstat(entry_name, dir_fd=gen_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(entry_st.st_mode) and not stat.S_ISLNK(entry_st.st_mode):
            candidates.append((entry_name, (entry_st.st_dev, entry_st.st_ino)))
    all_gen_ids = [name for name, _inode in candidates]
    if not candidates:
        return [], []
    candidate_map = dict(candidates)

    try:
        head = store.read_head()
        if head is None:
            return [], all_gen_ids
        verify_generation_head_and_manifest(
            store.step_dir,
            head,
            expected_step_id=store.step_id,
        )
    except WorkspaceError:
        return [], all_gen_ids

    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    ledger_refs = _ledger_referenced_generations(store.step_dir, store.step_id)
    if ledger_refs is None:
        return [], all_gen_ids
    protected = (
        store.pin_registry.protected_generations() | ledger_refs | {head.active_generation_id}
    )
    must_have_manifest = ledger_refs | {head.active_generation_id}

    # R15-01: Every protected generation MUST be independently located & verified under gen_fd;
    # any missing or unverifiable protected root immediately suspends GC.
    protected_root_ids: dict[str, tuple[int, int]] = {}
    protected_inode_ids: set[tuple[int, int]] = set()
    for gen_id in sorted(protected):
        root_inode = candidate_map.get(gen_id)
        if root_inode is None:
            return [], all_gen_ids
        m_path = store.generations_root / gen_id / MANIFEST_NAME
        if m_path.is_symlink():
            return [], all_gen_ids
        if gen_id in must_have_manifest and not m_path.is_file():
            return [], all_gen_ids
        if m_path.exists():
            try:
                manifest = ArtifactManifest.from_file(m_path)
            except WorkspaceError:
                return [], all_gen_ids
            if manifest.attempt_id != gen_id or manifest.step_id != store.step_id:
                return [], all_gen_ids
        try:
            p_subtree = snapshot_tree_inodes(gen_fd, gen_id, error_cls=GenerationCommitError)
        except (OSError, WorkspaceError):
            return [], all_gen_ids
        if p_subtree.get(()) != root_inode:
            return [], all_gen_ids
        protected_root_ids[gen_id] = root_inode
        protected_inode_ids.update(p_subtree.values())

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    deleted: list[str] = []
    retained: list[str] = []
    for gen_id, expected_target_id in candidates:
        if gen_id in protected:
            retained.append(gen_id)
            continue
        if expected_target_id in protected_inode_ids:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' shares an inode with a protected generation.",
                category="concurrency",
            )
        if not store.pin_registry.try_claim_for_deletion(gen_id):
            retained.append(gen_id)
            continue
        try:
            verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
            _verify_protected_roots_intact(gen_fd, protected_root_ids)
            try:
                cur_st = os.lstat(gen_id, dir_fd=gen_fd)
            except FileNotFoundError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Candidate generation '{gen_id}' vanished after deletion claim.",
                    category="concurrency",
                ) from exc
            if (
                stat.S_ISLNK(cur_st.st_mode)
                or not stat.S_ISDIR(cur_st.st_mode)
                or (cur_st.st_dev, cur_st.st_ino) != expected_target_id
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Candidate generation '{gen_id}' identity changed after deletion claim.",
                    category="concurrency",
                )

            # R15-01: Quarantine candidate into an exclusive 0o700 private directory BEFORE
            # snapshotting and unlinking so public-path writers cannot mutate files mid-delete.
            q_name = f".gc.{uuid.uuid4().hex[:16]}"
            os.mkdir(q_name, 0o700, dir_fd=gen_fd)
            q_fd = os.open(q_name, dir_flags, dir_fd=gen_fd)
            quarantined = False
            try:
                os.fchmod(q_fd, 0o700)
                os.rename(gen_id, gen_id, src_dir_fd=gen_fd, dst_dir_fd=q_fd)
                quarantined = True
                _verify_protected_roots_intact(gen_fd, protected_root_ids)
                subtree_ids = _validate_quarantined_candidate(
                    q_fd,
                    store.generations_root / q_name,
                    gen_id,
                    store.step_id,
                    expected_target_id,
                    protected_inode_ids,
                )
                _verify_protected_roots_intact(gen_fd, protected_root_ids)
                rmtree_in_dir_fd(
                    q_fd,
                    gen_id,
                    expected_parent_path=store.generations_root / q_name,
                    expected_target_id=expected_target_id,
                    expected_subtree_ids=subtree_ids,
                    forbidden_ids=protected_inode_ids,
                    reject_shared_files=True,
                    error_cls=GenerationCommitError,
                )
                quarantined = False
            except BaseException:
                if quarantined:
                    with suppress(OSError):
                        os.rename(gen_id, gen_id, src_dir_fd=q_fd, dst_dir_fd=gen_fd)
                raise
            finally:
                os.close(q_fd)
                with suppress(OSError):
                    os.rmdir(q_name, dir_fd=gen_fd)
        except BaseException:
            store.pin_registry.abort_deletion_claim(gen_id)
            raise
        store.pin_registry.finalize_deleted(gen_id)
        deleted.append(gen_id)

    return deleted, retained
