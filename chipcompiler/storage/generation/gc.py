"""Reachability GC, strict ledger parsing and private GC quarantine (R16-01/R16-03)."""

import json
import os
import stat
import uuid
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from pathlib import Path
from typing import cast

from chipcompiler.data.flow.document import (
    FlowLedgerRecordError,
    _validate_step_records,
    _validate_step_states,
)
from chipcompiler.data.schema_versions import (
    FLOW_JSON,
    UnsupportedSchemaVersionError,
    ensure_supported_schema_version,
)
from chipcompiler.data.step.projection import validate_generation_pointer
from chipcompiler.data.types import StateEnum
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.paths import (
    open_dir_nofollow,
    validate_single_component,
    verify_dir_fd_identity,
)
from chipcompiler.storage.generation.reflink import PROJECTABLE_DIRS
from chipcompiler.storage.generation.tree import rmtree_in_dir_fd, snapshot_tree_inodes
from chipcompiler.storage.generation.verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)

from .models import GenerationStoreProtocol

_STEP_STATES = frozenset(state.value for state in StateEnum)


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


def _ledger_referenced_generations(step_dir: Path, step_id: str) -> dict[str, set[str]] | None:
    """Return ``generation_id -> claimed manifest_sha256 digests`` from ``home/flow.json`` and
    ``state.json``.

    Reuses canonical ``ensure_supported_schema_version``, ``_validate_step_records``, and
    ``_validate_step_states`` for ``home/flow.json`` and enforces exact integer schema version,
    required fields, and 64-hex pointer digests on both files. Any anomaly returns ``None`` to
    suspend GC (R16-03 / R17-05).
    """
    refs: dict[str, set[str]] = {}
    flow_path = step_dir.parent / "home" / "flow.json"
    if flow_path.is_symlink():
        return None
    if flow_path.exists():
        raw_doc = _read_json_nofollow(flow_path)
        if not isinstance(raw_doc, dict):
            return None
        doc = cast("dict[str, object]", raw_doc)
        try:
            ensure_supported_schema_version(FLOW_JSON, flow_path, doc)
            if "steps" not in doc or not isinstance(doc.get("steps"), list):
                return None
            _validate_step_records(doc)
            _validate_step_states(doc)
        except (UnsupportedSchemaVersionError, FlowLedgerRecordError, ValueError, TypeError):
            return None
        steps = cast("list[dict[str, object]]", doc["steps"])
        for rec in steps:
            name = cast("str", rec["name"])
            rec_dir = cast("str", rec["directory"])
            try:
                validate_single_component(rec_dir, label="step directory")
                gid, sha = validate_generation_pointer(rec, step_name=name)
                if gid is not None:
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
            if rec_dir != step_dir.name and name == step_id:
                return None
            if rec_dir == step_dir.name and gid is not None and sha is not None:
                refs.setdefault(gid, set()).add(sha)

    state_path = step_dir / "state.json"
    if state_path.is_symlink():
        return None
    if state_path.exists():
        raw_sdoc = _read_json_nofollow(state_path)
        if not isinstance(raw_sdoc, dict):
            return None
        sdoc = cast("dict[str, object]", raw_sdoc)
        raw_sv = sdoc.get("schema_version")
        if type(raw_sv) is not int or raw_sv != 1:
            return None
        s_step = sdoc.get("step")
        if not isinstance(s_step, str) or not s_step.strip() or s_step != step_id:
            return None
        s_tool = sdoc.get("tool")
        if not isinstance(s_tool, str) or not s_tool.strip():
            return None
        s_state = sdoc.get("state")
        if not isinstance(s_state, str) or s_state not in _STEP_STATES:
            return None
        try:
            sgid, ssha = validate_generation_pointer(sdoc, step_name=step_id)
            if sgid is not None:
                validate_single_component(
                    sgid,
                    label="active_generation_id",
                    forbid_dot_prefix=True,
                    forbidden_names=(HEAD_NAME,),
                )
        except WorkspaceError:
            return None
        if sgid is not None and ssha is not None:
            refs.setdefault(sgid, set()).add(ssha)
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


def _artifact_matches_manifest_entry(
    gen_dir: Path,
    entry: ArtifactEntry,
    est: os.stat_result,
    *,
    protected_inode_ids: AbstractSet[tuple[int, int]] = frozenset(),
) -> bool:
    inode = (est.st_dev, est.st_ino)
    if not stat.S_ISREG(est.st_mode) or inode in protected_inode_ids:
        return False
    if inode == (entry.dev, entry.ino) and est.st_nlink == 1:
        return True
    if est.st_size != entry.size_bytes:
        return False
    if est.st_nlink != 1 and inode != (entry.dev, entry.ino):
        return False
    try:
        verify_artifact_entry_file(gen_dir, gen_dir.name, entry, inode_mode="prior_generation")
    except (OSError, WorkspaceError):
        return False
    return True


def _verify_protected_generation_snapshot(
    gen_fd: int,
    generations_root: Path,
    gen_id: str,
    step_id: str,
    expected_root_inode: tuple[int, int],
    *,
    expected_manifest_shas: AbstractSet[str] = frozenset(),
) -> set[tuple[int, int]] | None:
    """Verify protected generation has a valid manifest AND every declared manifest file matches
    the live subtree snapshot AND every ledger-claimed digest matches, returning ALL protected
    inodes (manifest + live tree) or None to suspend GC (R16-01 / R17-05).
    """
    m_path = generations_root / gen_id / MANIFEST_NAME
    if m_path.is_symlink() or not m_path.is_file():
        return None
    try:
        manifest = ArtifactManifest.from_file(m_path)
    except WorkspaceError:
        return None
    if manifest.attempt_id != gen_id or manifest.step_id != step_id:
        return None
    if any(claimed != manifest.manifest_sha256 for claimed in expected_manifest_shas):
        return None
    try:
        p_subtree = snapshot_tree_inodes(gen_fd, gen_id, error_cls=GenerationCommitError)
    except (OSError, WorkspaceError):
        return None
    if p_subtree.get(()) != expected_root_inode:
        return None

    gen_dir = generations_root / gen_id
    observed_files: dict[tuple[str, ...], os.stat_result] = {}
    for rel, inode_id in p_subtree.items():
        if not rel:
            continue
        try:
            est = gen_dir.joinpath(*rel).lstat()
        except OSError:
            return None
        if (est.st_dev, est.st_ino) != inode_id:
            return None
        if stat.S_ISDIR(est.st_mode):
            continue
        if not stat.S_ISREG(est.st_mode) or (rel == (MANIFEST_NAME,) and est.st_nlink != 1):
            return None
        observed_files[rel] = est

    if (MANIFEST_NAME,) not in observed_files:
        return None
    expected_map = {tuple(item.relative_path.split("/")): item for item in manifest.files}
    non_manifest = {k: v for k, v in observed_files.items() if k != (MANIFEST_NAME,)}
    if set(non_manifest.keys()) != set(expected_map.keys()):
        return None
    inodes = set(p_subtree.values())
    for rel, entry in expected_map.items():
        if entry.dev is not None and entry.ino is not None:
            inodes.add((entry.dev, entry.ino))
        if not _artifact_matches_manifest_entry(gen_dir, entry, non_manifest[rel]):
            return None
    return inodes


def _validate_quarantined_candidate(
    q_fd: int,
    q_path: Path,
    gen_id: str,
    step_id: str,
    expected_target_id: tuple[int, int],
    protected_inode_ids: AbstractSet[tuple[int, int]],
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Verify a quarantined GC candidate has a valid manifest and contains no protected inodes,
    nested manifests, symlinks, unsafe hardlinks, or manifest mismatches before unlinking (R16-01).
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
        if (
            not stat.S_ISREG(est.st_mode)
            or (rel == (MANIFEST_NAME,) and est.st_nlink != 1)
            or (est.st_dev, est.st_ino) != subtree_ids[rel]
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate generation '{gen_id}' contains shared/non-regular file "
                f"'{('/'.join(rel))}'.",
                category="concurrency",
            )
        observed_files[rel] = est

    if (MANIFEST_NAME,) not in observed_files:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Candidate generation '{gen_id}' lacks '{MANIFEST_NAME}'; refusing blind deletion.",
            category="concurrency",
        )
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
        if not _artifact_matches_manifest_entry(
            cand_dir, entry, est, protected_inode_ids=protected_inode_ids
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Candidate artifact '{entry.relative_path}' inode diverged before GC.",
                category="concurrency",
            )
    return subtree_ids


def _set_dir_mode_nofollow(
    parent_fd: int, name: str, expected_id: tuple[int, int], mode: int
) -> None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dfd = os.open(name, dir_flags, dir_fd=parent_fd)
    try:
        st = os.fstat(dfd)
        if (st.st_dev, st.st_ino) != expected_id:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Directory '{name}' identity changed before mode transition.",
                category="concurrency",
            )
        os.fchmod(dfd, mode)
    finally:
        os.close(dfd)


def collect_garbage_locked(
    store: GenerationStoreProtocol, gen_fd: int
) -> tuple[list[str], list[str]]:
    """3-class reachability GC anchored to locked ``gen_fd``, independent protected manifest &
    subtree verification, private ``0o700`` candidate quarantine, and canonical ledger validation
    (R15-01 / R15-03 / R16-01 / R16-03).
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
        store.pin_registry.protected_generations()
        | set(ledger_refs.keys())
        | {head.active_generation_id}
    )

    # R15-01 / R16-01 / R17-05: EVERY protected generation MUST exist under gen_fd with a valid
    # manifest whose digest matches any ledger pointer AND whose files/inodes match the live tree.
    protected_root_ids: dict[str, tuple[int, int]] = {}
    protected_inode_ids: set[tuple[int, int]] = set()
    for gen_id in sorted(protected):
        root_inode = candidate_map.get(gen_id)
        if root_inode is None:
            return [], all_gen_ids
        p_inodes = _verify_protected_generation_snapshot(
            gen_fd,
            store.generations_root,
            gen_id,
            store.step_id,
            root_inode,
            expected_manifest_shas=ledger_refs.get(gen_id, frozenset()),
        )
        if p_inodes is None:
            return [], all_gen_ids
        protected_root_ids[gen_id] = root_inode
        protected_inode_ids.update(p_inodes)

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
            orig_root_mode = stat.S_IMODE(cur_st.st_mode)
            q_name = f".gc.{uuid.uuid4().hex[:16]}"
            os.mkdir(q_name, 0o700, dir_fd=gen_fd)
            q_fd = os.open(q_name, dir_flags, dir_fd=gen_fd)
            quarantined = False
            deleting_started = False
            mode_changed = False
            try:
                os.fchmod(q_fd, 0o700)
                if (orig_root_mode & 0o200) == 0:
                    _set_dir_mode_nofollow(gen_fd, gen_id, expected_target_id, 0o700)
                    mode_changed = True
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
                # R16-01: Once deletion begins, NEVER restore a partially deleted dir to gen_fd.
                deleting_started = True
                rmtree_in_dir_fd(
                    q_fd,
                    gen_id,
                    expected_parent_path=store.generations_root / q_name,
                    expected_target_id=expected_target_id,
                    expected_subtree_ids=subtree_ids,
                    forbidden_ids=protected_inode_ids,
                    reject_shared_names=frozenset({MANIFEST_NAME}),
                    allow_chmod_readonly=True,
                    error_cls=GenerationCommitError,
                )
                quarantined = False
            except BaseException:
                if quarantined and not deleting_started:
                    with suppress(OSError):
                        os.rename(gen_id, gen_id, src_dir_fd=q_fd, dst_dir_fd=gen_fd)
                        if mode_changed:
                            _set_dir_mode_nofollow(
                                gen_fd, gen_id, expected_target_id, orig_root_mode
                            )
                elif mode_changed and not quarantined:
                    with suppress(OSError):
                        _set_dir_mode_nofollow(gen_fd, gen_id, expected_target_id, orig_root_mode)
                raise
            finally:
                os.close(q_fd)
                if not deleting_started or not quarantined:
                    with suppress(OSError):
                        os.rmdir(q_name, dir_fd=gen_fd)
        except BaseException:
            store.pin_registry.abort_deletion_claim(gen_id)
            raise
        store.pin_registry.finalize_deleted(gen_id)
        deleted.append(gen_id)

    _prune_committed_staging_dirs(
        store,
        protected_inode_ids=protected_inode_ids,
        committed_ids=set(candidate_map.keys()) | set(deleted),
    )
    return deleted, retained


def _prune_committed_staging_dirs(
    store: GenerationStoreProtocol,
    *,
    protected_inode_ids: AbstractSet[tuple[int, int]],
    committed_ids: AbstractSet[str],
) -> None:
    """Reclaim orphaned ``.staging/<attempt_id>`` trees for already-committed generations."""
    staging_root = store.staging_root
    if not committed_ids or staging_root.is_symlink() or not staging_root.is_dir():
        return
    uncertain_dir = store.generations_root / ".uncertain"
    with suppress(OSError, WorkspaceError):
        sroot_fd = open_dir_nofollow(
            staging_root.parent,
            (staging_root.name,),
            create=False,
            error_cls=GenerationCommitError,
            category="contract",
        )
        try:
            pruned_any = False
            for entry_name in sorted(os.listdir(sroot_fd)):
                if entry_name.startswith(".") or entry_name not in committed_ids:
                    continue
                if (uncertain_dir / f"{entry_name}.json").exists():
                    continue
                try:
                    st = os.lstat(entry_name, dir_fd=sroot_fd)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                target_id = (st.st_dev, st.st_ino)
                if target_id in protected_inode_ids:
                    continue
                with suppress(OSError, WorkspaceError):
                    rmtree_in_dir_fd(
                        sroot_fd,
                        entry_name,
                        expected_parent_path=staging_root,
                        expected_target_id=target_id,
                        forbidden_ids=protected_inode_ids,
                        reject_shared_files=True,
                        allow_chmod_readonly=True,
                        missing_ok=True,
                        error_cls=GenerationCommitError,
                    )
                    pruned_any = True
            if pruned_any:
                os.fsync(sroot_fd)
        finally:
            os.close(sroot_fd)
