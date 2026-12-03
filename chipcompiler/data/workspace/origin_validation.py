"""Containment validation and directory-inode pinning for ``workspace/origin/``."""

import errno
import os
import stat
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility.file import fd_is_within_root


@dataclass
class OriginValidationContext:
    """Validated root, nearest existing ancestor, and pinned directory identities."""

    workspace_dir: Path
    origin_dir: Path
    origin_root: Path
    walk_anchor: Path
    origin_id: tuple[int, int] | None
    pinned_dirs: dict[Path, tuple[int, int]]
    allowed_symlink_dirs: set[Path]


def destination_slot(dst: Path) -> Path:
    """Return the publish slot (resolved parent directory + leaf name) replaced by os.replace."""
    return dst.parent.resolve() / dst.name


def _record_pin(
    path_abs: Path,
    dev_ino: tuple[int, int],
    *,
    is_symlink: bool,
    pinned_dirs: dict[Path, tuple[int, int]],
    allowed_symlink_dirs: set[Path],
) -> None:
    """Record a validated directory identity and reject conflicting re-observations."""
    prior = pinned_dirs.get(path_abs)
    if prior is not None:
        prior_is_symlink = path_abs in allowed_symlink_dirs
        if prior != dev_ino or prior_is_symlink != is_symlink:
            raise ValueError(f"directory changed during validation: {path_abs}")
        return
    pinned_dirs[path_abs] = dev_ino
    if is_symlink:
        allowed_symlink_dirs.add(path_abs)


def _open_checked_child(
    parent_fd: int,
    part: str,
    cur_path: Path,
    *,
    root_id: tuple[int, int],
    root_path: Path,
    pinned_dirs: dict[Path, tuple[int, int]],
    allowed_symlink_dirs: set[Path],
    escape_msg: str,
    file_msg: str,
) -> int | None:
    """Open one child directory, validating containment and inode from the same open fd."""
    try:
        child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        is_symlink = False
    except FileNotFoundError:
        if cur_path in pinned_dirs:
            raise ValueError(f"directory vanished during validation: {cur_path}") from None
        return None
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        # Linux returns ENOTDIR (POSIX also allows ELOOP) for O_DIRECTORY | O_NOFOLLOW
        # on a symlink; distinguish a symlink from a non-directory via dir_fd lstat.
        try:
            lst = os.lstat(part, dir_fd=parent_fd)
        except FileNotFoundError:
            if cur_path in pinned_dirs:
                raise ValueError(f"directory vanished during validation: {cur_path}") from None
            return None
        if not stat.S_ISLNK(lst.st_mode):
            raise ValueError(file_msg) from None
        is_symlink = True
        try:
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
        except NotADirectoryError:
            raise ValueError(file_msg) from None
        except FileNotFoundError:
            if not cur_path.resolve().is_relative_to(root_path):
                raise ValueError(escape_msg) from None
            raise ValueError(f"broken directory symlink: {cur_path}") from None
        try:
            if not fd_is_within_root(child_fd, root_id):
                raise ValueError(escape_msg)
        except BaseException:
            with suppress(OSError):
                os.close(child_fd)
            raise

    try:
        st = os.fstat(child_fd)
        _record_pin(
            cur_path,
            (st.st_dev, st.st_ino),
            is_symlink=is_symlink,
            pinned_dirs=pinned_dirs,
            allowed_symlink_dirs=allowed_symlink_dirs,
        )
    except BaseException:
        with suppress(OSError):
            os.close(child_fd)
        raise
    return child_fd


def validate_origin_dir(origin_dir: Path, workspace_dir: Path) -> OriginValidationContext:
    """Validate *origin_dir* inside *workspace_dir* and pin the nearest existing ancestor."""
    workspace_abs = Path(os.path.abspath(workspace_dir))
    origin_abs = Path(os.path.abspath(origin_dir))
    pinned_dirs: dict[Path, tuple[int, int]] = {}
    allowed_symlink_dirs: set[Path] = set()

    # Record the nearest existing ancestor of workspace_dir so previously absent workspaces
    # still have a pinned base and walk all newly created components with O_NOFOLLOW.
    walk_anchor = workspace_abs
    while not walk_anchor.exists() and walk_anchor.parent != walk_anchor:
        walk_anchor = walk_anchor.parent

    anchor_fd = os.open(str(walk_anchor), os.O_RDONLY | os.O_DIRECTORY)
    owned_fds = [anchor_fd]
    try:
        anchor_st = os.fstat(anchor_fd)
        anchor_id = (anchor_st.st_dev, anchor_st.st_ino)
        pinned_dirs[walk_anchor] = anchor_id
        anchor_real = Path(os.path.realpath(walk_anchor))
        ws_rel = workspace_abs.relative_to(walk_anchor)
        workspace_root = anchor_real / ws_rel if ws_rel != Path(".") else anchor_real

        if not origin_abs.is_relative_to(workspace_abs):
            origin_root = origin_abs.resolve()
            if not origin_root.is_relative_to(workspace_root):
                raise ValueError(
                    f"Refusing to write workspace origin outside workspace: {origin_dir}"
                )
            if origin_root.exists() and not origin_root.is_dir():
                raise ValueError(f"workspace origin exists as a file: {origin_root}")
            origin_id = None
            if origin_abs.exists() or origin_abs.is_symlink():
                try:
                    ofd = os.open(str(origin_abs), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    is_sym = False
                except OSError as exc:
                    if exc.errno not in (errno.ELOOP, errno.ENOTDIR) or not origin_abs.is_symlink():
                        raise
                    ofd = os.open(str(origin_abs), os.O_RDONLY | os.O_DIRECTORY)
                    is_sym = True
                owned_fds.append(ofd)
                if not fd_is_within_root(ofd, anchor_id):
                    raise ValueError(
                        f"Refusing to write workspace origin outside workspace: {origin_dir}"
                    )
                ost = os.fstat(ofd)
                origin_id = (ost.st_dev, ost.st_ino)
                _record_pin(
                    origin_abs,
                    origin_id,
                    is_symlink=is_sym,
                    pinned_dirs=pinned_dirs,
                    allowed_symlink_dirs=allowed_symlink_dirs,
                )
            return OriginValidationContext(
                workspace_dir=workspace_abs,
                origin_dir=origin_abs,
                origin_root=origin_root,
                walk_anchor=walk_anchor,
                origin_id=origin_id,
                pinned_dirs=pinned_dirs,
                allowed_symlink_dirs=allowed_symlink_dirs,
            )

        # If workspace_abs itself does not exist yet, origin_abs cannot exist either.
        if walk_anchor != workspace_abs:
            rel_origin = origin_abs.relative_to(workspace_abs)
            origin_root = workspace_root / rel_origin
            return OriginValidationContext(
                workspace_dir=workspace_abs,
                origin_dir=origin_abs,
                origin_root=origin_root,
                walk_anchor=walk_anchor,
                origin_id=None,
                pinned_dirs=pinned_dirs,
                allowed_symlink_dirs=allowed_symlink_dirs,
            )

        cur_fd = anchor_fd
        cur_path = workspace_abs
        origin_id: tuple[int, int] | None = anchor_id if origin_abs == workspace_abs else None
        for part in origin_abs.relative_to(workspace_abs).parts:
            cur_path = cur_path / part
            child_fd = _open_checked_child(
                cur_fd,
                part,
                cur_path,
                root_id=anchor_id,
                root_path=workspace_root,
                pinned_dirs=pinned_dirs,
                allowed_symlink_dirs=allowed_symlink_dirs,
                escape_msg=f"Refusing to write workspace origin outside workspace: {origin_dir}",
                file_msg=f"workspace origin exists as a file: {cur_path}",
            )
            if child_fd is None:
                origin_id = None
                break
            owned_fds.append(child_fd)
            cur_fd = child_fd
            if cur_path == origin_abs:
                ost = os.fstat(cur_fd)
                origin_id = (ost.st_dev, ost.st_ino)
        origin_root = origin_abs.resolve()
        if not origin_root.is_relative_to(workspace_root):
            raise ValueError(f"Refusing to write workspace origin outside workspace: {origin_dir}")
        return OriginValidationContext(
            workspace_dir=workspace_abs,
            origin_dir=origin_abs,
            origin_root=origin_root,
            walk_anchor=walk_anchor,
            origin_id=origin_id,
            pinned_dirs=pinned_dirs,
            allowed_symlink_dirs=allowed_symlink_dirs,
        )
    finally:
        for fd in reversed(owned_fds):
            with suppress(OSError):
                os.close(fd)


def _open_origin_for_validation(ctx: OriginValidationContext) -> int | None:
    """Open the validated origin directory and verify its inode has not changed."""
    if ctx.origin_id is None:
        if ctx.origin_dir.exists() or ctx.origin_dir.is_symlink():
            raise ValueError(f"workspace origin changed during validation: {ctx.origin_dir}")
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY
    if ctx.origin_dir not in ctx.allowed_symlink_dirs:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(ctx.origin_dir), flags)
    except OSError as exc:
        raise ValueError(f"workspace origin changed during validation: {ctx.origin_dir}") from exc
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) != ctx.origin_id:
        with suppress(OSError):
            os.close(fd)
        raise ValueError(f"workspace origin changed during validation: {ctx.origin_dir}")
    return fd


def _validate_dir_chain(
    ctx: OriginValidationContext,
    target_dir: Path,
    context: str,
    *,
    escape_msg: str,
    parent_file_msg: str,
    target_file_msg: str | None = None,
) -> int | None:
    """Walk from pinned origin_dir down to *target_dir*, validating & pinning every component."""
    origin_fd = _open_origin_for_validation(ctx)
    if origin_fd is None:
        return None
    target_abs = Path(os.path.abspath(target_dir))
    if not target_abs.is_relative_to(ctx.origin_dir):
        with suppress(OSError):
            os.close(origin_fd)
        raise ValueError(escape_msg)
    assert ctx.origin_id is not None
    parts = target_abs.relative_to(ctx.origin_dir).parts
    if not parts:
        return origin_fd
    cur_fd = origin_fd
    cur_path = ctx.origin_dir
    try:
        for idx, part in enumerate(parts):
            cur_path = cur_path / part
            is_last = idx == len(parts) - 1
            file_msg = (
                target_file_msg
                if is_last and target_file_msg is not None
                else f"{parent_file_msg}: {cur_path}"
            )
            child_fd = _open_checked_child(
                cur_fd,
                part,
                cur_path,
                root_id=ctx.origin_id,
                root_path=ctx.origin_root,
                pinned_dirs=ctx.pinned_dirs,
                allowed_symlink_dirs=ctx.allowed_symlink_dirs,
                escape_msg=escape_msg,
                file_msg=file_msg,
            )
            os.close(cur_fd)
            if child_fd is None:
                return None
            cur_fd = child_fd
        return cur_fd
    except BaseException:
        with suppress(OSError):
            os.close(cur_fd)
        raise


def validate_file_destination(dst: str, ctx: OriginValidationContext, context: str) -> Path:
    """Verify *dst* stays inside *ctx.origin_root* with no file/directory type conflicts."""
    dst_path = Path(dst)
    escape_msg = f"Refusing to copy filelist entry outside workspace origin: {context}"
    parent_fd = _validate_dir_chain(
        ctx,
        dst_path.parent,
        context,
        escape_msg=escape_msg,
        parent_file_msg="filelist destination parent exists as a file",
    )
    if parent_fd is not None:
        try:
            try:
                leaf_st = os.lstat(dst_path.name, dir_fd=parent_fd)
            except FileNotFoundError:
                leaf_st = None
            if leaf_st is not None:
                if stat.S_ISDIR(leaf_st.st_mode):
                    raise ValueError(f"filelist destination exists as a directory: {dst}")
                if stat.S_ISLNK(leaf_st.st_mode):
                    try:
                        target_st = os.stat(dst_path.name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        target_st = None
                    if target_st is not None and stat.S_ISDIR(target_st.st_mode):
                        raise ValueError(f"filelist destination exists as a directory: {dst}")
        finally:
            with suppress(OSError):
                os.close(parent_fd)
    resolved_dst = dst_path.resolve()
    if not resolved_dst.is_relative_to(ctx.origin_root):
        raise ValueError(escape_msg)
    if resolved_dst.exists() and resolved_dst.is_dir():
        raise ValueError(f"filelist destination exists as a directory: {dst}")
    return resolved_dst


def validate_dir_destination(dst: str, ctx: OriginValidationContext, context: str) -> Path:
    """Verify directory *dst* stays inside *ctx.origin_root* and does not conflict with a file."""
    dst_path = Path(dst)
    escape_msg = f"Refusing to create include directory outside workspace origin: {context}"
    dir_fd = _validate_dir_chain(
        ctx,
        dst_path,
        context,
        escape_msg=escape_msg,
        parent_file_msg="filelist destination parent exists as a file",
        target_file_msg=f"include directory destination exists as a file: {dst}",
    )
    if dir_fd is not None:
        with suppress(OSError):
            os.close(dir_fd)
    resolved_dst = dst_path.resolve()
    if not resolved_dst.is_relative_to(ctx.origin_root):
        raise ValueError(escape_msg)
    if resolved_dst.exists() and not resolved_dst.is_dir():
        raise ValueError(f"include directory destination exists as a file: {dst}")
    return resolved_dst
