"""Umask-respecting file/directory permission helpers with owner read/write guarantees."""

import errno
import os
import stat
import threading
from pathlib import Path

_UMASK_LOCK = threading.Lock()


def current_umask() -> int:
    """Read the process umask without mutating it on Linux (/proc/self/status)."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("Umask:"):
                    return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    with _UMASK_LOCK:
        mask = os.umask(0o022)
        os.umask(mask)
    return mask


def default_file_mode() -> int:
    """Return the umask-respecting regular file mode with owner read/write guaranteed."""
    return (0o666 & ~current_umask()) | stat.S_IRUSR | stat.S_IWUSR


def default_dir_mode() -> int:
    """Return the umask-respecting directory mode with owner rwx guaranteed."""
    return (0o777 & ~current_umask()) | stat.S_IRWXU


def ensure_user_rw_mode(mode: int, *, is_dir: bool = False) -> int:
    """Preserve *mode* permission bits while ensuring owner read/write (and exec for dirs)."""
    required = stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR)
    return stat.S_IMODE(mode) | required


def ensure_path_user_rw(path: str | Path, *, is_dir: bool = False) -> None:
    """Ensure *path* has owner read/write (and exec for dirs) via a pinned ``O_NOFOLLOW`` fd."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if is_dir:
        flags |= getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR):
            return
        raise
    try:
        st = os.fstat(fd)
        is_directory = stat.S_ISDIR(st.st_mode)
        if not is_directory and not stat.S_ISREG(st.st_mode):
            return
        # Never mutate permissions through a shared hardlink alias.
        if not is_directory and st.st_nlink > 1:
            return
        mode = stat.S_IMODE(st.st_mode)
        target = ensure_user_rw_mode(mode, is_dir=is_dir or is_directory)
        if target != mode:
            os.fchmod(fd, target)
    finally:
        os.close(fd)
