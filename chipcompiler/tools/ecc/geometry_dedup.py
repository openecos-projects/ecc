"""Deduplicate identical immutable epoch files across step geometry snapshots."""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_MIN_BYTES = 4096
_HASH_CHUNK_BYTES = 1024 * 1024


def _file_sha256(path: Path) -> str:
    """Return the hex SHA-256 digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _epoch_blobs(geometry_dir: Path, min_bytes: int) -> list[tuple[Path, os.stat_result]]:
    """Collect regular non-symlink epoch files >= *min_bytes* under *geometry_dir*/epochs."""
    epochs_dir = geometry_dir / "epochs"
    if not epochs_dir.is_dir():
        return []
    blobs: list[tuple[Path, os.stat_result]] = []
    for epoch_dir in sorted(epochs_dir.iterdir()):
        if epoch_dir.is_symlink() or not epoch_dir.is_dir():
            continue
        for entry in sorted(epoch_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                stat_result = entry.stat()
            except OSError:
                continue
            if stat_result.st_size >= min_bytes:
                blobs.append((entry, stat_result))
    return blobs


def _sibling_geometry_dirs(workspace_dir: Path, self_geometry_dir: Path) -> list[Path]:
    """Return sibling step ``output/geometry`` directories within *workspace_dir*."""
    siblings: list[Path] = []
    if not workspace_dir.is_dir():
        return siblings
    for child in sorted(workspace_dir.iterdir()):
        if not child.is_dir():
            continue
        geo_dir = child / "output" / "geometry"
        if not (geo_dir / "epochs").is_dir():
            continue
        try:
            if geo_dir.resolve() == self_geometry_dir:
                continue
        except OSError:
            continue
        siblings.append(geo_dir)
    return siblings


def _replace_with_hardlink(target: Path, source: Path) -> bool:
    """Atomically replace *target* with a hardlink to *source*."""
    tmp_path = target.parent / f".{target.name}.dedup.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        os.link(source, tmp_path)
        os.replace(tmp_path, target)
        return True
    except OSError:
        return False
    finally:
        tmp_path.unlink(missing_ok=True)


def deduplicate_step_geometry(
    step_geometry_dir: Path,
    workspace_dir: Path | str | None = None,
    *,
    min_bytes: int = _DEFAULT_MIN_BYTES,
) -> int:
    """Hardlink identical immutable epoch files in *step_geometry_dir* to sibling steps.

    Compares regular files under ``<step_geometry_dir>/epochs/<epoch>/`` (of at least
    *min_bytes* bytes) against sibling step geometry snapshots in *workspace_dir*.
    Top-level files such as ``geometry.manifest`` and overlays under ``display/`` are
    never modified. Only files on the same filesystem with identical ``(name, size)``
    and SHA-256 content are hardlinked via atomic temporary link + replace.

    Returns the total number of bytes deduplicated.
    """
    try:
        resolved_self = step_geometry_dir.resolve()
        if not (resolved_self / "epochs").is_dir():
            return 0
        if workspace_dir is not None:
            resolved_ws = Path(workspace_dir).resolve()
        elif len(resolved_self.parents) >= 3:
            resolved_ws = resolved_self.parents[2]
        else:
            return 0

        targets = _epoch_blobs(resolved_self, min_bytes)
        if not targets:
            return 0
        target_keys = {(path.name, st.st_size) for path, st in targets}

        candidates: dict[tuple[str, int], list[tuple[Path, os.stat_result]]] = {}
        for sibling_geo in _sibling_geometry_dirs(resolved_ws, resolved_self):
            for sib_path, sib_stat in _epoch_blobs(sibling_geo, min_bytes):
                key = (sib_path.name, sib_stat.st_size)
                if key in target_keys:
                    candidates.setdefault(key, []).append((sib_path, sib_stat))
        if not candidates:
            return 0

        hash_cache: dict[tuple[int, int], str] = {}
        saved_bytes = 0
        for target_path, target_stat in targets:
            matches = [
                (cand_path, cand_stat)
                for cand_path, cand_stat in candidates.get(
                    (target_path.name, target_stat.st_size), ()
                )
                if cand_stat.st_dev == target_stat.st_dev
            ]
            if not matches:
                continue
            if any(cand_stat.st_ino == target_stat.st_ino for _, cand_stat in matches):
                continue

            target_digest = _file_sha256(target_path)
            seen_inodes: set[tuple[int, int]] = set()
            for cand_path, cand_stat in matches:
                inode_key = (cand_stat.st_dev, cand_stat.st_ino)
                if inode_key in seen_inodes:
                    continue
                seen_inodes.add(inode_key)
                cand_digest = hash_cache.get(inode_key)
                if cand_digest is None:
                    cand_digest = _file_sha256(cand_path)
                    hash_cache[inode_key] = cand_digest
                if cand_digest == target_digest and _replace_with_hardlink(target_path, cand_path):
                    saved_bytes += target_stat.st_size
                    break

        if saved_bytes > 0:
            logger.info(
                "Deduplicated %.1f MiB of immutable epoch geometry in %s",
                saved_bytes / (1024 * 1024),
                step_geometry_dir,
            )
        return saved_bytes
    except OSError as exc:
        logger.warning("Geometry deduplication skipped for %s: %s", step_geometry_dir, exc)
        return 0
