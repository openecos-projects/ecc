"""Target containment and collision checks for project RTL imports."""

import errno
import os
import stat
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from chipcompiler.project.records.import_journal import (
    IMPORT_JOURNAL_FILENAME,
    validate_import_destination_rel,
)
from chipcompiler.project.records.locking import MANIFEST_LOCK_FILENAME
from chipcompiler.project.records.manifest import CONFIG_FILENAME, MANIFEST_FILENAME
from chipcompiler.utility.file import fd_is_within_root
from chipcompiler.utility.filelist import (
    disambiguate_name,
    resolve_entry_path,
    resolve_real_path,
    safe_relative_alias,
)


class RtlImportError(RuntimeError):
    def __init__(self, code: str, message: str, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


def filelist_targets(
    entries: Sequence[str],
    base: Path,
    rtl_root: Path,
    *,
    reserved: Sequence[Path],
    directories: bool,
) -> dict[str, tuple[Path, Path]]:
    """Map entries in filelist order, reserving in-tree paths before naming external inputs."""
    taken = {rel.parts[0] for path in reserved if (rel := path.relative_to(rtl_root)).parts}
    resolved: dict[str, tuple[Path, Path]] = {}
    assigned: dict[tuple[Path, Path], Path] = {}
    for entry in dict.fromkeys(entries):
        source = Path(resolve_real_path(entry, str(base)))
        if directories and not source.is_dir():
            raise RtlImportError(
                "rtl_incdir_not_found", "filelist include directory was not found", str(source)
            )
        if not directories and not source.is_file():
            raise RtlImportError(
                "rtl_source_not_found", "filelist source was not found", str(source)
            )
        alias = safe_relative_alias(entry, str(base), source)
        named = Path(resolve_entry_path(entry, str(base))) if alias is None else base / alias
        in_tree = named.is_relative_to(base)
        relative = named.relative_to(base) if in_tree else Path(named.name or "include")
        resolved[entry] = (source, relative)
        if in_tree:
            target = contained_target(rtl_root / relative, rtl_root, source)
            assigned[source, relative] = target
            if relative.parts:
                taken.add(relative.parts[0])
            if (target_rel := target.relative_to(rtl_root)).parts:
                taken.add(target_rel.parts[0])

    targets: dict[str, tuple[Path, Path]] = {}
    claimed_dirs: dict[Path, Path] = {}
    for entry, (source, relative) in resolved.items():
        target = assigned.get((source, relative))
        if target is None:
            try:
                name = disambiguate_name(
                    relative.name,
                    str(source),
                    taken,
                    kind="include directories" if directories else "sources",
                )
            except ValueError as exc:
                raise RtlImportError(
                    "rtl_target_collision", str(exc), str(rtl_root / relative)
                ) from exc
            taken.add(name)
            target = contained_target(rtl_root / name, rtl_root, source)
            assigned[source, relative] = target
        if directories and claimed_dirs.setdefault(target, source) != source:
            raise RtlImportError(
                "rtl_target_collision",
                "multiple include directories map to the same target",
                str(target),
            )
        targets[entry] = (source, target)
    return targets


_PROTECTED_PROJECT_FILES = (
    CONFIG_FILENAME,
    MANIFEST_FILENAME,
    MANIFEST_LOCK_FILENAME,
    IMPORT_JOURNAL_FILENAME,
)


def _canonical_rel_in_root(
    root_fd: int,
    root_id: tuple[int, int],
    root: Path,
    rel_path: Path,
    err_source: Path,
    *,
    resolve_leaf_dir: bool = False,
) -> Path:
    """Resolve existing in-root directory symlinks in *rel_path* strictly through *root_fd*."""
    parts = list(rel_path.parts)
    if not parts:
        return rel_path
    dir_parts = parts if resolve_leaf_dir else parts[:-1]
    leaf: str | None = None if resolve_leaf_dir else parts[-1]
    canonical: list[str] = []
    cur_fd = root_fd
    root_real = Path(os.path.realpath(root))
    idx = 0
    hops = 0
    try:
        while idx < len(dir_parts):
            part = dir_parts[idx]
            if part in ("", "."):
                idx += 1
                continue
            if part == "..":
                if not canonical:
                    raise RtlImportError(
                        "rtl_path_escape",
                        "import target escapes its project destination",
                        str(err_source),
                    ) from None
                canonical.pop()
                dir_parts = canonical + dir_parts[idx + 1 :]
                canonical = []
                if cur_fd != root_fd:
                    os.close(cur_fd)
                    cur_fd = root_fd
                idx = 0
                continue
            try:
                child_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
            except FileNotFoundError:
                canonical.extend(dir_parts[idx:])
                break
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                try:
                    lst = os.lstat(part, dir_fd=cur_fd)
                except FileNotFoundError:
                    canonical.extend(dir_parts[idx:])
                    break
                if not stat.S_ISLNK(lst.st_mode):
                    canonical.extend(dir_parts[idx:])
                    break
                hops += 1
                if hops > 40:
                    raise RtlImportError(
                        "rtl_path_escape",
                        "import target escapes its project destination",
                        str(err_source),
                    ) from None
                try:
                    target_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
                except OSError:
                    canonical.extend(dir_parts[idx:])
                    break
                try:
                    if not fd_is_within_root(target_fd, root_id):
                        raise RtlImportError(
                            "rtl_path_escape",
                            "import target escapes its project destination",
                            str(err_source),
                        ) from None
                finally:
                    os.close(target_fd)
                link_raw = os.readlink(part, dir_fd=cur_fd)
                if os.path.isabs(link_raw):
                    root_prefix = str(root_real).rstrip(os.sep) + os.sep
                    if link_raw == str(root_real):
                        new_prefix: list[str] = []
                    elif link_raw.startswith(root_prefix):
                        suffix = link_raw[len(root_prefix) :].lstrip(os.sep)
                        new_prefix = [p for p in Path(suffix).parts if p not in ("", ".")]
                    else:
                        raise RtlImportError(
                            "rtl_path_escape",
                            "import target escapes its project destination",
                            str(err_source),
                        ) from None
                else:
                    link_parts = [p for p in Path(link_raw).parts if p not in ("", ".")]
                    new_prefix = canonical + link_parts
                dir_parts = new_prefix + dir_parts[idx + 1 :]
                canonical = []
                if cur_fd != root_fd:
                    os.close(cur_fd)
                    cur_fd = root_fd
                idx = 0
                continue
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = child_fd
            canonical.append(part)
            idx += 1
    finally:
        if cur_fd != root_fd:
            with suppress(OSError):
                os.close(cur_fd)
    return Path(*canonical) if leaf is None else Path(*canonical, leaf)


def resolve_target_in_root(
    root_fd: int,
    root: Path,
    allowed_root: Path,
    target: Path,
    source: Path,
    *,
    resolve_leaf_dir: bool = False,
) -> Path:
    """Resolve in-root directory aliases for *target* via *root_fd* within *allowed_root*."""
    root_abs = Path(os.path.abspath(root))
    allowed_abs = Path(os.path.abspath(allowed_root))
    target_abs = Path(os.path.abspath(target))
    if target_abs == root_abs or not target_abs.is_relative_to(root_abs):
        raise RtlImportError(
            "rtl_path_escape", "import target escapes its project destination", str(source)
        )
    root_st = os.fstat(root_fd)
    root_id = (root_st.st_dev, root_st.st_ino)
    rel = _canonical_rel_in_root(
        root_fd,
        root_id,
        root_abs,
        target_abs.relative_to(root_abs),
        source,
        resolve_leaf_dir=resolve_leaf_dir,
    )
    resolved = root_abs / rel
    if resolved != allowed_abs and allowed_abs not in resolved.parents:
        raise RtlImportError(
            "rtl_path_escape", "import target escapes its project destination", str(source)
        )
    return resolved


def contained_target(target: Path, root: Path, source: Path) -> Path:
    """Resolve *target*, refusing links outside its allowed project destination.

    RTL imports pass the project's ``rtl/``; timing inputs pass the project root.
    """
    target = target.resolve()
    if target != root and root not in target.parents:
        raise RtlImportError(
            "rtl_path_escape", "import target escapes its project destination", str(source)
        )
    return target


def _symlink_escapes_root(parent_fd: int, leaf_name: str, root_id: tuple[int, int]) -> bool:
    """Return True if symlink *leaf_name* in *parent_fd* points outside *root_id*."""
    link_target = os.readlink(leaf_name, dir_fd=parent_fd)
    target_parent = os.path.dirname(link_target) or "."
    try:
        target_dir_fd = (
            os.open(target_parent, os.O_RDONLY | os.O_DIRECTORY)
            if os.path.isabs(link_target)
            else os.open(target_parent, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
        )
    except OSError:
        return True
    try:
        return not fd_is_within_root(target_dir_fd, root_id)
    finally:
        with suppress(OSError):
            os.close(target_dir_fd)


def _open_rel_dir_in_root(
    root_fd: int, root_id: tuple[int, int], rel_dir: Path, err_target: Path
) -> int | None:
    """Walk *rel_dir* inside *root_fd*, returning an open fd (caller closes if != root_fd)."""
    cur_fd = root_fd
    try:
        for part in rel_dir.parts:
            try:
                child_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
            except FileNotFoundError:
                if cur_fd != root_fd:
                    os.close(cur_fd)
                return None
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                try:
                    lst = os.lstat(part, dir_fd=cur_fd)
                except FileNotFoundError:
                    if cur_fd != root_fd:
                        os.close(cur_fd)
                    return None
                if not stat.S_ISLNK(lst.st_mode):
                    raise RtlImportError(
                        "rtl_target_collision",
                        "target parent exists as a file",
                        str(err_target),
                    ) from None
                try:
                    child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
                except OSError:
                    raise RtlImportError(
                        "rtl_target_collision",
                        "target parent is not a valid directory",
                        str(err_target),
                    ) from None
                if not fd_is_within_root(child_fd, root_id):
                    os.close(child_fd)
                    raise RtlImportError(
                        "rtl_path_escape",
                        "import target escapes its project destination",
                        str(err_target),
                    ) from None
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = child_fd
        return cur_fd
    except BaseException:
        if cur_fd != root_fd:
            with suppress(OSError):
                os.close(cur_fd)
        raise


def _ensure_targets_available_in_dir(
    copied: Sequence[tuple[Path, Path]],
    *,
    force: bool,
    directories: Sequence[Path],
    project_root: Path,
    root_fd: int,
) -> None:
    root_abs = Path(os.path.abspath(project_root))
    root_st = os.fstat(root_fd)
    root_id = (root_st.st_dev, root_st.st_ino)
    protected_ids: set[tuple[int, int]] = set()
    for name in _PROTECTED_PROJECT_FILES:
        with suppress(OSError):
            pst = os.stat(name, dir_fd=root_fd)
            protected_ids.add((pst.st_dev, pst.st_ino))

    targets: set[Path] = set()
    for _source, target in copied:
        target_abs = Path(os.path.abspath(target))
        if target_abs == root_abs or not target_abs.is_relative_to(root_abs):
            raise RtlImportError(
                "rtl_path_escape", "import target escapes its project destination", str(target)
            )
        rel_path = target_abs.relative_to(root_abs)
        try:
            validate_import_destination_rel(rel_path, allow_new=True, is_dir=False)
        except OSError as exc:
            raise RtlImportError("rtl_path_escape", str(exc), str(target)) from exc
        if rel_path in targets:
            raise RtlImportError(
                "rtl_target_collision", "multiple inputs map to the same target", str(target)
            )
        targets.add(rel_path)
        parent_fd = _open_rel_dir_in_root(root_fd, root_id, rel_path.parent, target)
        if parent_fd is not None:
            try:
                try:
                    lst = os.lstat(rel_path.name, dir_fd=parent_fd)
                except FileNotFoundError:
                    lst = None
                if lst is not None:
                    if stat.S_ISDIR(lst.st_mode):
                        raise RtlImportError(
                            "rtl_target_collision", "target exists as a directory", str(target)
                        )
                    target_st = lst
                    if stat.S_ISLNK(lst.st_mode):
                        if _symlink_escapes_root(parent_fd, rel_path.name, root_id):
                            raise RtlImportError(
                                "rtl_path_escape",
                                "import target escapes its project destination",
                                str(target),
                            )
                        with suppress(OSError):
                            target_st = os.stat(rel_path.name, dir_fd=parent_fd)
                    if stat.S_ISDIR(target_st.st_mode):
                        raise RtlImportError(
                            "rtl_target_collision", "target exists as a directory", str(target)
                        )
                    if (lst.st_dev, lst.st_ino) in protected_ids or (
                        target_st.st_dev,
                        target_st.st_ino,
                    ) in protected_ids:
                        raise RtlImportError(
                            "rtl_path_escape",
                            "import target aliases a protected project file",
                            str(target),
                        )
                    if not force:
                        raise RtlImportError(
                            "rtl_target_exists",
                            "target exists; use --force to replace it",
                            str(target),
                        )
            finally:
                if parent_fd != root_fd:
                    with suppress(OSError):
                        os.close(parent_fd)

    for rel_target in sorted(targets):
        if any(parent in targets for parent in rel_target.parents if parent != Path(".")):
            raise RtlImportError(
                "rtl_target_collision",
                "one input maps into the target of another",
                str(root_abs / rel_target),
            )
    for directory in directories:
        dir_abs = Path(os.path.abspath(directory))
        if not dir_abs.is_relative_to(root_abs):
            raise RtlImportError(
                "rtl_path_escape",
                "import target escapes its project destination",
                str(directory),
            )
        rel_dir = dir_abs.relative_to(root_abs)
        if rel_dir != Path("."):
            try:
                validate_import_destination_rel(rel_dir, allow_new=True, is_dir=True)
            except OSError as exc:
                raise RtlImportError("rtl_path_escape", str(exc), str(directory)) from exc
        if rel_dir in targets or any(
            parent in targets for parent in rel_dir.parents if parent != Path(".")
        ):
            raise RtlImportError(
                "rtl_target_collision",
                "include directory collides with an import file target",
                str(directory),
            )
        if rel_dir != Path("."):
            dir_fd = _open_rel_dir_in_root(root_fd, root_id, rel_dir, directory)
            if dir_fd is not None and dir_fd != root_fd:
                with suppress(OSError):
                    os.close(dir_fd)


def ensure_targets_available(
    copied: Sequence[tuple[Path, Path]],
    *,
    force: bool,
    directories: Sequence[Path] = (),
    project_root: Path | None = None,
    root_fd: int | None = None,
) -> None:
    """Verify every import target stays inside *project_root* with no collisions."""
    if project_root is None:
        raise RtlImportError("missing_config", "project_root is required for target validation")
    if root_fd is not None:
        _ensure_targets_available_in_dir(
            copied,
            force=force,
            directories=directories,
            project_root=project_root,
            root_fd=root_fd,
        )
        return
    resolved_root = project_root.resolve()
    owned_fd = os.open(str(resolved_root), os.O_RDONLY | os.O_DIRECTORY)
    try:
        _ensure_targets_available_in_dir(
            copied,
            force=force,
            directories=directories,
            project_root=resolved_root,
            root_fd=owned_fd,
        )
    finally:
        with suppress(OSError):
            os.close(owned_fd)
