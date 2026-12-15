"""Persistent crash-recovery journal and synchronized reads for project imports.

Before replacing any live file under ``manifest_lock``, ``register_rtl``
fsyncs all backups and parent directories, validates the full journal
payload against the shared import destination policy, and persists +
fsyncs ``.ecc-import-journal.json``. The journal is unlinked only after
all published files, ``project.json``, and affected directories have been
synced (the commit point).

Recovery runs once upon exclusive ``manifest_lock`` acquisition; read-only
consumers synchronize against ``.manifest.lock`` with a shared lock (or a
verified lock-free double-check when no lock file exists yet) so readers
never observe uncommitted config/manifest/timing state and never deadlock
when called from inside an already-held ``manifest_lock``.
"""

import errno
import fcntl
import json
import os
import re
import stat
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar

from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME, is_project_lock_held
from chipcompiler.utility.file import PublishedEntry

IMPORT_JOURNAL_FILENAME = ".ecc-import-journal.json"
_CONFIG_FILENAME = "ecc.toml"
_MANIFEST_FILENAME = "project.json"
_TIMING_TEMPLATE_FILENAME = "timing_constraints_template.tcl"
_BACKUP_NAME_RE = re.compile(r"^\.ecc-bak-[0-9a-f]{32}$")
_SCRATCH_NAME_RE = re.compile(r"^\.ecc-(?:bak|new)-[0-9a-f]{32}$")
_JOURNAL_TOP_KEYS = frozenset({"version", "entries", "created_dirs"})
_JOURNAL_ENTRY_KEYS = frozenset({"rel_path", "backup_name", "backup_dev", "backup_ino"})
_RESERVED_ROOT_FILES = frozenset({MANIFEST_LOCK_FILENAME, IMPORT_JOURNAL_FILENAME})
_IMPORT_METADATA_FILES = frozenset(
    {Path(_CONFIG_FILENAME), Path(_MANIFEST_FILENAME), Path(_TIMING_TEMPLATE_FILENAME)}
)
_IMPORT_OWNED_SUBTREES = frozenset({"rtl", "constraints"})

_T = TypeVar("_T")


def _is_scratch_component(name: str) -> bool:
    return bool(_SCRATCH_NAME_RE.fullmatch(name))


def validate_import_destination_rel(
    rel_path: Path,
    *,
    allow_new: bool,
    is_dir: bool = False,
) -> Path:
    """Validate that *rel_path* lies inside the project scope owned by RTL/FE imports.

    Used identically by target preflight validation, journal serialization,
    and crash-recovery replay so every written journal is guaranteed replayable
    and replay can never touch unrelated workspace or project files.
    """
    if (
        "\x00" in str(rel_path)
        or rel_path.is_absolute()
        or not rel_path.parts
        or any(
            part in ("", ".", "..")
            or "\x00" in part
            or "/" in part
            or os.sep in part
            or _is_scratch_component(part)
            for part in rel_path.parts
        )
    ):
        raise OSError(f"unsafe import destination path: {rel_path}")
    if len(rel_path.parts) == 1 and rel_path.name in _RESERVED_ROOT_FILES:
        raise OSError(f"import destination aliases a protected control file: {rel_path}")
    if is_dir:
        if rel_path.parts[0] not in _IMPORT_OWNED_SUBTREES:
            raise OSError(f"import directory outside owned subtrees: {rel_path}")
        return rel_path
    if rel_path in _IMPORT_METADATA_FILES:
        if allow_new:
            raise OSError(f"project metadata file cannot be unlinked by import: {rel_path}")
        return rel_path
    if len(rel_path.parts) >= 2 and rel_path.parts[0] in _IMPORT_OWNED_SUBTREES:
        return rel_path
    raise OSError(f"import destination outside owned subtrees: {rel_path}")


def journal_exists_in_dir(root_fd: int) -> bool:
    """Return True iff the import journal lexically exists inside *root_fd*."""
    return _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None


def write_import_journal(
    root_fd: int,
    project_root: Path,
    published: Sequence[PublishedEntry],
    created_rel_dirs: Sequence[str],
) -> None:
    """Validate, atomically write, and fsync the crash-recovery journal inside *root_fd*."""
    root_abs = Path(os.path.abspath(project_root))
    entries = []
    for item in published:
        dest_abs = Path(os.path.abspath(item.dest))
        rel_path = str(dest_abs.relative_to(root_abs))
        if item.backup_name is None:
            entries.append(
                {
                    "rel_path": rel_path,
                    "backup_name": None,
                    "backup_dev": None,
                    "backup_ino": None,
                }
            )
        else:
            bak_st = os.lstat(item.backup_name, dir_fd=item.parent_fd)
            entries.append(
                {
                    "rel_path": rel_path,
                    "backup_name": item.backup_name,
                    "backup_dev": bak_st.st_dev,
                    "backup_ino": bak_st.st_ino,
                }
            )
    payload = {
        "version": 1,
        "entries": entries,
        "created_dirs": list(created_rel_dirs),
    }
    # Validate with the exact replay schema/policy BEFORE touching disk.
    _parse_and_validate_journal(payload)

    tmp_name: str | None = None
    tmp_fd: int | None = None
    for _ in range(128):
        candidate = f".{IMPORT_JOURNAL_FILENAME}.{uuid.uuid4().hex}.tmp"
        try:
            tmp_fd = os.open(
                candidate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=root_fd,
            )
            tmp_name = candidate
            break
        except FileExistsError:
            continue
    if tmp_fd is None or tmp_name is None:
        raise OSError("unable to allocate temporary import journal")
    replaced = False
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, IMPORT_JOURNAL_FILENAME, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        replaced = True
        os.fsync(root_fd)
    except BaseException:
        if not replaced:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=root_fd)
        raise


def remove_import_journal(root_fd: int, *, sync: bool = True) -> None:
    """Commit (or finalize clean rollback of) the import by removing the journal."""
    try:
        os.unlink(IMPORT_JOURNAL_FILENAME, dir_fd=root_fd)
    except FileNotFoundError:
        return
    if sync:
        os.fsync(root_fd)


def _validated_raw_rel_path(raw: object, *, allow_new: bool, is_dir: bool = False) -> Path:
    if not isinstance(raw, str) or not raw:
        raise OSError("corrupt import recovery journal: invalid relative path")
    try:
        return validate_import_destination_rel(Path(raw), allow_new=allow_new, is_dir=is_dir)
    except OSError as exc:
        raise OSError(f"corrupt import recovery journal: {exc}") from exc


def _validated_backup_spec(
    raw_entry: dict[object, object],
) -> tuple[str | None, int | None, int | None]:
    backup_name = raw_entry["backup_name"]
    backup_dev = raw_entry["backup_dev"]
    backup_ino = raw_entry["backup_ino"]
    if backup_name is None:
        if backup_dev is not None or backup_ino is not None:
            raise OSError("corrupt import recovery journal: unexpected inode on new-file entry")
        return None, None, None
    if not isinstance(backup_name, str) or not _BACKUP_NAME_RE.fullmatch(backup_name):
        raise OSError(f"corrupt import recovery journal: invalid backup name {backup_name!r}")
    if (
        type(backup_dev) is not int
        or type(backup_ino) is not int
        or backup_dev < 0
        or backup_ino < 0
    ):
        raise OSError("corrupt import recovery journal: invalid backup inode")
    return backup_name, backup_dev, backup_ino


def _parse_and_validate_journal(
    data: object,
) -> tuple[list[tuple[Path, str | None, int | None, int | None]], list[Path]]:
    if not isinstance(data, dict) or set(data.keys()) != _JOURNAL_TOP_KEYS:
        raise OSError("corrupt import recovery journal: invalid schema")
    version = data["version"]
    if type(version) is not int or version != 1:
        raise OSError(f"corrupt import recovery journal: unsupported version {version!r}")
    raw_entries = data["entries"]
    raw_dirs = data["created_dirs"]
    if not isinstance(raw_entries, list) or not isinstance(raw_dirs, list):
        raise OSError("corrupt import recovery journal: invalid entries or created_dirs")

    validated_entries: list[tuple[Path, str | None, int | None, int | None]] = []
    seen_dests: set[Path] = set()
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict) or set(raw_entry.keys()) != _JOURNAL_ENTRY_KEYS:
            raise OSError("corrupt import recovery journal: invalid entry fields")
        backup_name, backup_dev, backup_ino = _validated_backup_spec(raw_entry)
        rel_path = _validated_raw_rel_path(
            raw_entry["rel_path"], allow_new=backup_name is None, is_dir=False
        )
        if rel_path in seen_dests:
            raise OSError(f"corrupt import recovery journal: duplicate destination {rel_path}")
        seen_dests.add(rel_path)
        validated_entries.append((rel_path, backup_name, backup_dev, backup_ino))

    validated_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for raw_dir in raw_dirs:
        rel_dir = _validated_raw_rel_path(raw_dir, allow_new=True, is_dir=True)
        if rel_dir in seen_dirs:
            raise OSError(f"corrupt import recovery journal: duplicate created_dir {rel_dir}")
        seen_dirs.add(rel_dir)
        validated_dirs.append(rel_dir)

    return validated_entries, validated_dirs


def _open_rel_dir_nofollow(root_fd: int, rel_dir: Path) -> int | None:
    """Open *rel_dir* beneath *root_fd* without following symlinks.

    Returns ``None`` ONLY when a path component genuinely does not exist
    (``FileNotFoundError``). Any permission, symlink, type, or I/O error
    propagates so recovery never skips an uninspectable directory.
    """
    if rel_dir.is_absolute():
        raise OSError(f"unsafe absolute journal directory: {rel_dir}")
    if rel_dir == Path("."):
        return root_fd
    cur_fd = root_fd
    try:
        for part in rel_dir.parts:
            if part in ("", ".", "..") or "/" in part or os.sep in part:
                raise OSError(f"unsafe journal directory component: {rel_dir}")
            try:
                child_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
            except FileNotFoundError:
                if cur_fd != root_fd:
                    os.close(cur_fd)
                return None
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = child_fd
        return cur_fd
    except BaseException:
        if cur_fd != root_fd:
            with suppress(OSError):
                os.close(cur_fd)
        raise


def recover_incomplete_import_locked(root_fd: int) -> bool:
    """Replay and clear an incomplete import journal inside *root_fd* under ``manifest_lock``."""
    try:
        jfd = os.open(IMPORT_JOURNAL_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
    except FileNotFoundError:
        return False
    try:
        with os.fdopen(jfd, "r", encoding="utf-8") as handle:
            _require_recovery_allowed()
            data = json.load(handle)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OSError(f"corrupt import recovery journal: {exc}") from exc

    validated_entries, validated_dirs = _parse_and_validate_journal(data)

    problems: list[str] = []
    for rel_path, backup_name, backup_dev, backup_ino in reversed(validated_entries):
        leaf_name = rel_path.name
        try:
            parent_fd = _open_rel_dir_nofollow(root_fd, rel_path.parent)
        except OSError as exc:
            problems.append(f"{rel_path}: {exc}")
            continue
        if parent_fd is None:
            if backup_name is not None:
                problems.append(
                    f"{rel_path}: parent directory missing; cannot restore backup {backup_name}"
                )
            continue
        try:
            if backup_name is None:
                with suppress(FileNotFoundError):
                    os.unlink(leaf_name, dir_fd=parent_fd)
                # Always sync parent even if already unlinked so retries establish durability.
                os.fsync(parent_fd)
                continue
            try:
                bak_st = os.lstat(backup_name, dir_fd=parent_fd)
            except FileNotFoundError:
                try:
                    cur_st = os.lstat(leaf_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    problems.append(f"{rel_path}: backup {backup_name} and target are both missing")
                    continue
                if (cur_st.st_dev, cur_st.st_ino) == (backup_dev, backup_ino):
                    # Already restored on an earlier attempt; still sync parent before commit.
                    os.fsync(parent_fd)
                    continue
                problems.append(
                    f"{rel_path}: backup {backup_name} missing and target inode does not match"
                )
                continue
            if (bak_st.st_dev, bak_st.st_ino) != (backup_dev, backup_ino):
                problems.append(
                    f"{rel_path}: backup {backup_name} inode does not match recorded journal"
                )
                continue
            try:
                cur_st = os.lstat(leaf_name, dir_fd=parent_fd)
            except FileNotFoundError:
                cur_st = None
            if (
                cur_st is not None
                and not stat.S_ISLNK(bak_st.st_mode)
                and not stat.S_ISLNK(cur_st.st_mode)
                and (bak_st.st_dev, bak_st.st_ino) == (cur_st.st_dev, cur_st.st_ino)
            ):
                os.unlink(backup_name, dir_fd=parent_fd)
            else:
                os.replace(backup_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError as exc:
            problems.append(f"{rel_path}: {exc}")
        finally:
            if parent_fd != root_fd:
                with suppress(OSError):
                    os.close(parent_fd)

    for rel_dir in reversed(validated_dirs):
        try:
            parent_fd = _open_rel_dir_nofollow(root_fd, rel_dir.parent)
        except OSError as exc:
            problems.append(f"{rel_dir}: {exc}")
            continue
        if parent_fd is None:
            continue
        try:
            try:
                os.rmdir(rel_dir.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    problems.append(f"{rel_dir}: {exc}")
                    continue
            os.fsync(parent_fd)
        except OSError as exc:
            problems.append(f"{rel_dir}: {exc}")
        finally:
            if parent_fd != root_fd:
                with suppress(OSError):
                    os.close(parent_fd)

    if problems:
        raise OSError(f"import recovery failed: {'; '.join(problems)}")
    os.fsync(root_fd)
    remove_import_journal(root_fd, sync=True)
    return True


def _lstat_in_dir(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None


def _open_and_read_in_dir(dir_fd: int, filename: str) -> bytes:
    fd = os.open(filename, os.O_RDONLY, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


_inspection = ContextVar("project_inspection", default=False)


@contextmanager
def read_without_recovery():
    """Observe committed project state without replaying an interrupted import."""
    token = _inspection.set(True)
    try:
        yield
    finally:
        _inspection.reset(token)


def _require_recovery_allowed() -> None:
    if _inspection.get():
        raise OSError("Project import recovery is pending.")


def run_project_read_consistent(
    project_dir: str | Path,
    reader: Callable[[int], _T],
    *,
    dir_fd: int | None = None,
    blocking: bool = True,
) -> _T:
    """Execute *reader(root_fd)* synchronized with import recovery and ``manifest_lock``.

    - If the current thread already holds ``manifest_lock`` for this directory,
      invokes *reader(root_fd)* directly without re-locking.
    - Otherwise takes a shared ``flock`` on ``.manifest.lock`` (opened read-only
      so read-only directories work) and runs *reader(root_fd)* inside it.
    - If an incomplete import journal is present, upgrades to exclusive
      ``manifest_lock`` (honoring *blocking*) to replay recovery once, then runs
      *reader(root_fd)* under that lock.
    - When ``.manifest.lock`` does not exist yet, runs a verified read-only pass
      checking that neither ``.manifest.lock`` nor the journal appeared during
      *reader(root_fd)*, retrying under lock if a writer started concurrently.
    """
    from chipcompiler.project.manifest_write import manifest_lock

    owned_root_fd: int | None = None
    root_fd = dir_fd
    if root_fd is None:
        owned_root_fd = os.open(str(project_dir), os.O_RDONLY | os.O_DIRECTORY)
        root_fd = owned_root_fd
    try:
        root_st = os.fstat(root_fd)
        root_id = (root_st.st_dev, root_st.st_ino)
        if is_project_lock_held(root_id):
            return reader(root_fd)

        lock_flags = fcntl.LOCK_SH if blocking else (fcntl.LOCK_SH | fcntl.LOCK_NB)
        for _ in range(32):
            try:
                lock_fd: int | None = os.open(
                    MANIFEST_LOCK_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd
                )
            except FileNotFoundError:
                lock_fd = None

            if lock_fd is not None:
                needs_recovery = False
                retry = False
                try:
                    lock_st = os.fstat(lock_fd)
                    if stat.S_ISDIR(lock_st.st_mode):
                        if _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                            raise IsADirectoryError(
                                errno.EISDIR,
                                "manifest lock path is a directory",
                                MANIFEST_LOCK_FILENAME,
                            )
                        result = reader(root_fd)
                        cur_lock = _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME)
                        if (
                            cur_lock is not None
                            and stat.S_ISDIR(cur_lock.st_mode)
                            and (cur_lock.st_dev, cur_lock.st_ino)
                            == (lock_st.st_dev, lock_st.st_ino)
                            and _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is None
                        ):
                            return result
                        retry = True
                    else:
                        fcntl.flock(lock_fd, lock_flags)
                        try:
                            cur_lock = _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME)
                            if cur_lock is None or (cur_lock.st_dev, cur_lock.st_ino) != (
                                lock_st.st_dev,
                                lock_st.st_ino,
                            ):
                                retry = True
                            elif _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                                needs_recovery = True
                            else:
                                return reader(root_fd)
                        finally:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    with suppress(OSError):
                        os.close(lock_fd)

                if retry:
                    continue
                if needs_recovery:
                    _require_recovery_allowed()
                    with manifest_lock(project_dir, blocking=blocking, dir_fd=root_fd):
                        return reader(root_fd)
                continue

            if _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                _require_recovery_allowed()
                with manifest_lock(project_dir, blocking=blocking, dir_fd=root_fd):
                    return reader(root_fd)

            result = reader(root_fd)
            if (
                _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME) is None
                and _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is None
            ):
                return result
        raise OSError("concurrent manifest lock state changed repeatedly during read")
    finally:
        if owned_root_fd is not None:
            with suppress(OSError):
                os.close(owned_root_fd)


def read_project_file_consistent(
    project_dir: str | Path,
    filename: str,
    *,
    dir_fd: int | None = None,
    blocking: bool = True,
) -> bytes:
    """Read *filename* in *project_dir* synchronized with import recovery and locking."""
    return run_project_read_consistent(
        project_dir,
        lambda root_fd: _open_and_read_in_dir(root_fd, filename),
        dir_fd=dir_fd,
        blocking=blocking,
    )
