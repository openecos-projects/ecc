"""Writer-isolated private copy-on-seal & owned assembly cleanup (R14-F02 / R15-02 / R16-02).

Extracted from ``chipcompiler.engine.storage.commit`` to keep storage modules cohesive and < 700 L.
Every published artifact and manifest inode is constructed anonymously via Linux ``O_TMPFILE``
(mode ``0o000``, zero directory entries until ``fchmod(0o444)`` + ``fsync`` completes) with a
strict ``0o000`` sibling fallback, inside an exclusive ``0o700`` private assembly wrapper whose
cleanup is strictly ownership-bound and non-recursive on publish.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.step.generation_lock import (
    open_dir_nofollow,
    verify_dir_fd_identity,
)
from chipcompiler.data.step.generation_verify import (
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
)
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError


@dataclass(frozen=True)
class SealedAssembly:
    """Writer-isolated assembly directory ready for atomic publish rename into ``gen_fd``."""

    parent_name: str
    parent_fd: int
    parent_inode: tuple[int, int]
    attempt_id: str
    attempt_fd: int
    attempt_id_inode: tuple[int, int]
    manifest: ArtifactManifest
    manifest_sha256: str
    manifest_inode: tuple[int, int]
    sealed_ctimes: dict[str, int]
    created_files: tuple[tuple[tuple[str, ...], tuple[int, int]], ...]
    created_dirs: tuple[tuple[tuple[str, ...], tuple[int, int]], ...]


def _stream_and_seal_fd(
    dst_fd: int,
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    label: str,
    expect_nlink: int,
) -> tuple[str, int, os.stat_result]:
    """Write payload, verify birth isolation, apply ``fchmod(0o444)`` BEFORE ``fsync``."""
    birth_st = os.fstat(dst_fd)
    if (
        not stat.S_ISREG(birth_st.st_mode)
        or birth_st.st_nlink != expect_nlink
        or (birth_st.st_mode & 0o222) != 0
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Sealed inode birth isolation check failed for '{label}'.",
            category="concurrency",
        )
    hasher = hashlib.sha256()
    size_bytes = 0
    if src_fd is not None:
        while chunk := os.read(src_fd, 1024 * 1024):
            view = memoryview(chunk)
            while view:
                written = os.write(dst_fd, view)
                view = view[written:]
            hasher.update(chunk)
            size_bytes += len(chunk)
    else:
        payload = raw_bytes or b""
        view = memoryview(payload)
        while view:
            written = os.write(dst_fd, view)
            view = view[written:]
        hasher.update(payload)
        size_bytes = len(payload)

    # R15-02: Apply read-only 0o444 mode BEFORE the final file durability fsync barrier.
    os.fchmod(dst_fd, 0o444)
    os.fsync(dst_fd)
    post_st = os.fstat(dst_fd)
    if (
        post_st.st_nlink != expect_nlink
        or (post_st.st_mode & 0o222) != 0
        or (post_st.st_mode & 0o444) != 0o444
        or post_st.st_size != size_bytes
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Sealed file '{label}' failed post-fsync immutability verification.",
            category="concurrency",
        )
    return hasher.hexdigest(), size_bytes, post_st


def _try_seal_via_tmpfile(
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    dst_parent_fd: int,
    dst_parent_path: Path,
    leaf: str,
    label: str,
) -> tuple[str, int, tuple[int, int], int] | None:
    """Seal into an anonymous Linux ``O_TMPFILE`` inode (zero visible pathname until sealed)."""
    o_tmpfile = getattr(os, "O_TMPFILE", 0)
    if not o_tmpfile:
        return None
    try:
        tfd = os.open(".", o_tmpfile | os.O_WRONLY, 0o000, dir_fd=dst_parent_fd)
    except OSError:
        return None
    linked = False
    try:
        digest, size_bytes, post_st = _stream_and_seal_fd(
            tfd,
            src_fd=src_fd,
            raw_bytes=raw_bytes,
            label=label,
            expect_nlink=0,
        )
        try:
            os.link(
                f"/proc/self/fd/{tfd}",
                leaf,
                dst_dir_fd=dst_parent_fd,
                follow_symlinks=True,
            )
            linked = True
        except OSError:
            if src_fd is not None:
                os.lseek(src_fd, 0, os.SEEK_SET)
            return None
    finally:
        os.close(tfd)

    try:
        os.chmod(dst_parent_path / leaf, 0o444)
        final_st = os.lstat(leaf, dir_fd=dst_parent_fd)
        if (
            stat.S_ISLNK(final_st.st_mode)
            or not stat.S_ISREG(final_st.st_mode)
            or (final_st.st_dev, final_st.st_ino) != (post_st.st_dev, post_st.st_ino)
            or final_st.st_nlink != 1
            or (final_st.st_mode & 0o222) != 0
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed file '{label}' inode/mode diverged after link.",
                category="concurrency",
            )
        os.fsync(dst_parent_fd)
        return digest, size_bytes, (post_st.st_dev, post_st.st_ino), final_st.st_ctime_ns
    except GenerationCommitError:
        if linked:
            with suppress(OSError):
                os.unlink(leaf, dir_fd=dst_parent_fd)
        raise
    except OSError as exc:
        if linked:
            with suppress(OSError):
                os.unlink(leaf, dir_fd=dst_parent_fd)
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to seal '{label}' read-only (0o444): {exc}",
            category="concurrency",
        ) from exc


def _seal_stream_to_private_inode(
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    dst_parent_fd: int,
    dst_parent_path: Path,
    leaf: str,
    label: str,
) -> tuple[str, int, tuple[int, int], int]:
    """Seal bytes onto an isolated ``0o000 -> 0o444`` inode and materialize at *leaf* (R16-02)."""
    tmpfile_res = _try_seal_via_tmpfile(
        src_fd=src_fd,
        raw_bytes=raw_bytes,
        dst_parent_fd=dst_parent_fd,
        dst_parent_path=dst_parent_path,
        leaf=leaf,
        label=label,
    )
    if tmpfile_res is not None:
        return tmpfile_res

    tmp_name = f".seal.{leaf}.{uuid.uuid4().hex[:10]}"
    dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    dst_created = False
    try:
        dst_fd = os.open(tmp_name, dst_flags, 0o000, dir_fd=dst_parent_fd)
        dst_created = True
        try:
            digest, size_bytes, post_st = _stream_and_seal_fd(
                dst_fd,
                src_fd=src_fd,
                raw_bytes=raw_bytes,
                label=label,
                expect_nlink=1,
            )
        finally:
            os.close(dst_fd)
        os.replace(tmp_name, leaf, src_dir_fd=dst_parent_fd, dst_dir_fd=dst_parent_fd)
        dst_created = False
        os.chmod(dst_parent_path / leaf, 0o444)
        final_st = os.lstat(leaf, dir_fd=dst_parent_fd)
        if (
            stat.S_ISLNK(final_st.st_mode)
            or not stat.S_ISREG(final_st.st_mode)
            or (final_st.st_dev, final_st.st_ino) != (post_st.st_dev, post_st.st_ino)
            or final_st.st_nlink != 1
            or (final_st.st_mode & 0o222) != 0
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed file '{label}' inode/mode diverged after replace.",
                category="concurrency",
            )
        os.fsync(dst_parent_fd)
    except GenerationCommitError:
        if dst_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dst_parent_fd)
        raise
    except OSError as exc:
        if dst_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dst_parent_fd)
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to seal '{label}' read-only (0o444): {exc}",
            category="concurrency",
        ) from exc
    return digest, size_bytes, (post_st.st_dev, post_st.st_ino), final_st.st_ctime_ns


def _ensure_assembly_subdir(
    attempt_fd: int,
    parts: Sequence[str],
    created_dirs: list[tuple[tuple[str, ...], tuple[int, int]]],
    seen_dirs: set[tuple[str, ...]],
) -> int:
    """Walk/create subdirectories inside ``attempt_fd`` and record every owned directory inode."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(attempt_fd)
    prefix: tuple[str, ...] = ()
    try:
        for part in parts:
            prefix = (*prefix, part)
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=cur_fd)
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                if prefix not in seen_dirs:
                    st = os.fstat(next_fd)
                    seen_dirs.add(prefix)
                    created_dirs.append((prefix, (st.st_dev, st.st_ino)))
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _cleanup_owned_assembly_contents(
    gen_fd: int,
    parent_name: str,
    parent_inode: tuple[int, int],
    attempt_id: str,
    attempt_inode: tuple[int, int] | None,
    created_files: Sequence[tuple[tuple[str, ...], tuple[int, int]]],
    created_dirs: Sequence[tuple[tuple[str, ...], tuple[int, int]]],
) -> None:
    """Remove ONLY positively identified owned files and directories inside ``parent_name``
    (R16-02). Never recursively deletes foreign entries moved into the wrapper.
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        pfd = os.open(parent_name, dir_flags, dir_fd=gen_fd)
    except OSError:
        return
    try:
        pst = os.fstat(pfd)
        if (pst.st_dev, pst.st_ino) != parent_inode:
            return
        if attempt_inode is not None:
            try:
                afd = os.open(attempt_id, dir_flags, dir_fd=pfd)
            except OSError:
                afd = -1
            if afd >= 0:
                try:
                    ast = os.fstat(afd)
                    if (ast.st_dev, ast.st_ino) == attempt_inode:
                        with suppress(OSError):
                            os.fchmod(afd, 0o700)
                        for d_parts, d_inode in created_dirs:
                            _chmod_owned_rel_dir(afd, d_parts, d_inode, 0o700)
                        for f_parts, f_inode in reversed(created_files):
                            _unlink_owned_rel_file(afd, f_parts, f_inode)
                        for d_parts, d_inode in reversed(created_dirs):
                            _rmdir_owned_rel_dir(afd, d_parts, d_inode)
                finally:
                    os.close(afd)
                with suppress(OSError):
                    ast_now = os.lstat(attempt_id, dir_fd=pfd)
                    if (
                        not stat.S_ISLNK(ast_now.st_mode)
                        and (
                            ast_now.st_dev,
                            ast_now.st_ino,
                        )
                        == attempt_inode
                    ):
                        os.rmdir(attempt_id, dir_fd=pfd)
    finally:
        os.close(pfd)
    with suppress(OSError):
        pst_now = os.lstat(parent_name, dir_fd=gen_fd)
        if not stat.S_ISLNK(pst_now.st_mode) and (pst_now.st_dev, pst_now.st_ino) == parent_inode:
            os.rmdir(parent_name, dir_fd=gen_fd)


def _open_rel_parent_fd(root_fd: int, dir_parts: Sequence[str]) -> int | None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(root_fd)
    try:
        for part in dir_parts:
            next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except OSError:
        os.close(cur_fd)
        return None


def _chmod_owned_rel_dir(
    root_fd: int, parts: Sequence[str], expected_inode: tuple[int, int], mode: int
) -> None:
    dfd = _open_rel_parent_fd(root_fd, parts)
    if dfd is None:
        return
    try:
        st = os.fstat(dfd)
        if (st.st_dev, st.st_ino) == expected_inode:
            with suppress(OSError):
                os.fchmod(dfd, mode)
    finally:
        os.close(dfd)


def _unlink_owned_rel_file(
    root_fd: int, parts: Sequence[str], expected_inode: tuple[int, int]
) -> None:
    pfd = _open_rel_parent_fd(root_fd, parts[:-1])
    if pfd is None:
        return
    try:
        leaf = parts[-1]
        st = os.lstat(leaf, dir_fd=pfd)
        if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == expected_inode:
            os.unlink(leaf, dir_fd=pfd)
    except OSError:
        pass
    finally:
        os.close(pfd)


def _rmdir_owned_rel_dir(
    root_fd: int, parts: Sequence[str], expected_inode: tuple[int, int]
) -> None:
    pfd = _open_rel_parent_fd(root_fd, parts[:-1])
    if pfd is None:
        return
    try:
        leaf = parts[-1]
        st = os.lstat(leaf, dir_fd=pfd)
        if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == expected_inode:
            os.rmdir(leaf, dir_fd=pfd)
    except OSError:
        pass
    finally:
        os.close(pfd)


def build_sealed_assembly(
    *,
    gen_fd: int,
    generations_root: Path,
    staging_dir: Path,
    step_id: str,
    attempt_id: str,
    writer_generation: int,
    upstream_generation_ids: dict[str, str],
    validated_rels: Sequence[str],
) -> SealedAssembly:
    """Seal all validated artifacts and manifest inside an exclusive ``0o700`` private directory
    under locked ``gen_fd``, sealing internal subdirectories ``0o555`` before rename (R16-02).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    parent_name = f".seal.{uuid.uuid4().hex[:16]}"
    parent_created = False
    parent_fd = -1
    parent_inode: tuple[int, int] | None = None
    attempt_fd = -1
    attempt_inode: tuple[int, int] | None = None
    created_files: list[tuple[tuple[str, ...], tuple[int, int]]] = []
    created_dirs: list[tuple[tuple[str, ...], tuple[int, int]]] = []
    seen_dirs: set[tuple[str, ...]] = set()
    sealed_ctimes: dict[str, int] = {}

    try:
        verify_dir_fd_identity(gen_fd, generations_root, error_cls=GenerationCommitError)
        os.mkdir(parent_name, 0o700, dir_fd=gen_fd)
        parent_created = True
        parent_fd = os.open(parent_name, dir_flags, dir_fd=gen_fd)
        os.fchmod(parent_fd, 0o700)
        pst = os.fstat(parent_fd)
        parent_inode = (pst.st_dev, pst.st_ino)

        os.mkdir(attempt_id, 0o755, dir_fd=parent_fd)
        attempt_fd = os.open(attempt_id, dir_flags, dir_fd=parent_fd)
        attempt_st = os.fstat(attempt_fd)
        attempt_inode = (attempt_st.st_dev, attempt_st.st_ino)
        assembly_attempt_dir = generations_root / parent_name / attempt_id

        entries: list[ArtifactEntry] = []
        for rel in validated_rels:
            parts = tuple(rel.split("/"))
            src_parent_fd = open_dir_nofollow(
                staging_dir,
                parts[:-1],
                create=False,
                error_cls=GenerationCommitError,
                category="contract",
            )
            dst_parent_fd = -1
            try:
                dst_parent_fd = _ensure_assembly_subdir(
                    attempt_fd, parts[:-1], created_dirs, seen_dirs
                )
                dst_parent_path = assembly_attempt_dir.joinpath(*parts[:-1])
                leaf = parts[-1]
                src_fd = os.open(leaf, src_flags, dir_fd=src_parent_fd)
                try:
                    src_st = os.fstat(src_fd)
                    if not stat.S_ISREG(src_st.st_mode):
                        raise GenerationCommitError(
                            "artifact.unsupported_file_type",
                            f"Non-regular file forbidden inside immutable generation: {rel}",
                            category="contract",
                        )
                    if src_st.st_nlink > 1:
                        raise GenerationCommitError(
                            "artifact.shared_inode_forbidden",
                            f"Staged artifact shares a mutable hardlink "
                            f"(nlink={src_st.st_nlink}): {rel}",
                            category="contract",
                        )
                    digest, size_bytes, finode, ctime_ns = _seal_stream_to_private_inode(
                        src_fd=src_fd,
                        raw_bytes=None,
                        dst_parent_fd=dst_parent_fd,
                        dst_parent_path=dst_parent_path,
                        leaf=leaf,
                        label=rel,
                    )
                finally:
                    os.close(src_fd)
            finally:
                if dst_parent_fd >= 0:
                    os.close(dst_parent_fd)
                os.close(src_parent_fd)
            created_files.append((parts, finode))
            sealed_ctimes[rel] = ctime_ns
            entries.append(
                ArtifactEntry(
                    relative_path=rel,
                    sha256=digest,
                    size_bytes=size_bytes,
                    dev=finode[0],
                    ino=finode[1],
                )
            )

        manifest = ArtifactManifest(
            schema_version=1,
            step_id=step_id,
            attempt_id=attempt_id,
            writer_generation=writer_generation,
            upstream_generation_ids=upstream_generation_ids,
            files=tuple(entries),
        )
        manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        manifest_sha, _msize, manifest_inode, m_ctime_ns = _seal_stream_to_private_inode(
            src_fd=None,
            raw_bytes=manifest_bytes,
            dst_parent_fd=attempt_fd,
            dst_parent_path=assembly_attempt_dir,
            leaf=MANIFEST_NAME,
            label=f"{attempt_id}/{MANIFEST_NAME}",
        )
        created_files.append(((MANIFEST_NAME,), manifest_inode))
        sealed_ctimes[MANIFEST_NAME] = m_ctime_ns

        # R16-01/02: Seal all internal subdirectories 0o555 bottom-up + fsync before publish.
        for d_parts, d_inode in reversed(created_dirs):
            dfd = _open_rel_parent_fd(attempt_fd, d_parts)
            if dfd is None:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Sealed assembly subdirectory vanished: {'/'.join(d_parts)}",
                    category="concurrency",
                )
            try:
                dst = os.fstat(dfd)
                if (dst.st_dev, dst.st_ino) != d_inode:
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Sealed assembly subdirectory inode changed: {'/'.join(d_parts)}",
                        category="concurrency",
                    )
                os.fchmod(dfd, 0o555)
                os.fsync(dfd)
            finally:
                os.close(dfd)

        os.fsync(attempt_fd)
        os.fsync(parent_fd)
        return SealedAssembly(
            parent_name=parent_name,
            parent_fd=parent_fd,
            parent_inode=parent_inode,
            attempt_id=attempt_id,
            attempt_fd=attempt_fd,
            attempt_id_inode=attempt_inode,
            manifest=manifest,
            manifest_sha256=manifest_sha,
            manifest_inode=manifest_inode,
            sealed_ctimes=sealed_ctimes,
            created_files=tuple(created_files),
            created_dirs=tuple(created_dirs),
        )
    except BaseException:
        if attempt_fd >= 0:
            with suppress(OSError):
                os.close(attempt_fd)
        if parent_fd >= 0:
            with suppress(OSError):
                os.close(parent_fd)
        if parent_created and parent_inode is not None:
            _cleanup_owned_assembly_contents(
                gen_fd,
                parent_name,
                parent_inode,
                attempt_id,
                attempt_inode,
                created_files,
                created_dirs,
            )
        raise


def cleanup_sealed_assembly(
    gen_fd: int,
    assembly: SealedAssembly,
    *,
    published: bool,
) -> bool:
    """Clean up owned assembly wrapper safely (R16-02).

    When *published* is True, performs ONLY a non-recursive ``os.rmdir`` on the verified wrapper
    directory and returns False if unexpected foreign entries appeared inside it (never deleting
    foreign entries!). When *published* is False, removes only positively identified owned files
    and directories.
    """
    unexpected_foreign = False
    if published:
        try:
            pst = os.fstat(assembly.parent_fd)
            if (pst.st_dev, pst.st_ino) == assembly.parent_inode:
                leftover = os.listdir(assembly.parent_fd)
                if leftover:
                    unexpected_foreign = True
        except OSError:
            pass
    with suppress(OSError):
        os.close(assembly.attempt_fd)
    with suppress(OSError):
        os.close(assembly.parent_fd)
    if published:
        if not unexpected_foreign:
            with suppress(OSError):
                pst_now = os.lstat(assembly.parent_name, dir_fd=gen_fd)
                if (
                    not stat.S_ISLNK(pst_now.st_mode)
                    and (pst_now.st_dev, pst_now.st_ino) == assembly.parent_inode
                ):
                    os.rmdir(assembly.parent_name, dir_fd=gen_fd)
        return not unexpected_foreign
    _cleanup_owned_assembly_contents(
        gen_fd,
        assembly.parent_name,
        assembly.parent_inode,
        assembly.attempt_id,
        assembly.attempt_id_inode,
        assembly.created_files,
        assembly.created_dirs,
    )
    return True
