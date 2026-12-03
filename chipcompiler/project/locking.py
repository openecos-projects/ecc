"""Project-domain file lock helper."""

import fcntl
import os
import threading
from contextlib import contextmanager

MANIFEST_LOCK_FILENAME = ".manifest.lock"

_HELD_PROJECT_LOCKS = threading.local()


def _held_lock_counts() -> dict[tuple[int, int], int]:
    counts: dict[tuple[int, int], int] | None = getattr(_HELD_PROJECT_LOCKS, "counts", None)
    if counts is None:
        counts = {}
        _HELD_PROJECT_LOCKS.counts = counts
    return counts


def is_project_lock_held(root_id: tuple[int, int]) -> bool:
    """Return True iff the current thread holds an exclusive manifest lock on *root_id*."""
    return _held_lock_counts().get(root_id, 0) > 0


@contextmanager
def track_project_lock(root_id: tuple[int, int]):
    """Record exclusive lock ownership for *root_id* on the current thread."""
    counts = _held_lock_counts()
    counts[root_id] = counts.get(root_id, 0) + 1
    try:
        yield
    finally:
        remaining = counts.get(root_id, 1) - 1
        if remaining <= 0:
            counts.pop(root_id, None)
        else:
            counts[root_id] = remaining


@contextmanager
def flock_file(
    path: str, *, exclusive: bool = True, blocking: bool = True, dir_fd: int | None = None
):
    fd = (
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o666)
        if dir_fd is None
        else os.open(
            os.path.basename(path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o666,
            dir_fd=dir_fd,
        )
    )
    with os.fdopen(fd, "a") as lock_file:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(lock_file.fileno(), flags)
        try:
            yield lock_file
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
