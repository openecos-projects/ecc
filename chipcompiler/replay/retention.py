"""Bound completed Replay history while protecting current and the latest predecessor."""

import json
import logging
import re
import shutil
import uuid
from contextlib import contextmanager

from chipcompiler.replay.storage import read_pointer, replay_root, within
from chipcompiler.utility.workspace_lock import workspace_lock

logger = logging.getLogger(__name__)


def prune_completed(root):
    """Keep the current result and one completed predecessor; never follow links."""
    if root.is_symlink():
        return
    retired = []
    try:
        with workspace_lock(root):
            current = read_pointer(root)
            if current.get("status") not in {"complete", "diagnostic_only"}:
                return
            attempts = root / "attempts"
            if attempts.is_symlink() or not attempts.is_dir():
                return
            attempts = within(root, attempts)
            candidates = set()
            completed = []
            for path in attempts.iterdir():
                if (
                    path.is_symlink()
                    or not path.is_dir()
                    or not re.fullmatch(r"[0-9a-f]{32}", path.name)
                ):
                    continue
                candidates.add(path)
                manifest = path / "manifest.json"
                try:
                    if manifest.is_symlink() or not manifest.is_file():
                        continue
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        continue
                    if (
                        data.get("attempt_id") == path.name
                        and data.get("status") in {"complete", "diagnostic_only"}
                        and path.name != current.get("attempt_id")
                    ):
                        completed.append((manifest.stat().st_mtime_ns, path))
                except (OSError, ValueError):
                    continue
            completed.sort(key=lambda item: item[0], reverse=True)
            garbage = root / ".retired"
            if garbage.is_symlink():
                raise ValueError("Replay retirement directory is a symlink")
            garbage.mkdir(exist_ok=True)
            within(root, garbage)
            keep = {path for path in candidates if path.name == current.get("attempt_id")}
            if completed:
                keep.add(completed[0][1])
            for path in keep:
                capture = path / "capture"
                if not capture.is_symlink() and capture.is_dir():
                    capture.rename(garbage / uuid.uuid4().hex)
            for path in candidates - keep:
                destination = garbage / path.name
                if destination.is_symlink() or destination.exists():
                    continue
                path.rename(destination)
            for path in garbage.iterdir():
                if (
                    not path.is_symlink()
                    and path.is_dir()
                    and re.fullmatch(r"[0-9a-f]{32}", path.name)
                ):
                    claimed = garbage / f".deleting-{uuid.uuid4().hex}"
                    path.rename(claimed)
                    retired.append(claimed)
    except (OSError, ValueError):
        logger.warning("Replay history cleanup deferred", exc_info=True)
    finally:
        # Large deletions never hold the publication lock. Open viewers reject
        # a changed current pointer before seeking into an older recording.
        for path in retired:
            try:
                shutil.rmtree(path)
            except OSError:
                logger.warning("Cannot remove retired Replay directory %s", path, exc_info=True)
                try:
                    with workspace_lock(root):
                        path.rename(path.parent / uuid.uuid4().hex)
                except OSError:
                    logger.warning(
                        "Cannot requeue retired Replay directory %s", path, exc_info=True
                    )


def discard_capture(root, attempt: str) -> None:
    """Remove only staging owned by this attempt."""
    try:
        attempts = root / "attempts"
        directory = attempts / attempt
        if any(path.is_symlink() for path in (root, attempts, directory)):
            return
        for name in ("capture", "input_geometry", "input_geometry.tmp"):
            path = directory / name
            if not path.is_symlink() and path.is_dir():
                shutil.rmtree(within(attempts, path))
    except (OSError, ValueError):
        logger.warning("Cannot remove raw Replay capture for %s", attempt, exc_info=True)


def cleanup_replay(step, attempt: str | None) -> None:
    if attempt is None:
        return
    root = replay_root(step)
    if root is None or root.is_symlink():
        return
    try:
        pointer = read_pointer(root)
        if pointer.get("attempt_id") != attempt:
            return
        if pointer.get("status") == "unavailable":
            discard_capture(root, attempt)
        elif pointer.get("status") in {"complete", "diagnostic_only"}:
            prune_completed(root)
    except (OSError, ValueError):
        logger.warning("Cannot clean up Replay for %s", step.name, exc_info=True)


@contextmanager
def cleanup_after_completion(step, attempt: str | None):
    """Let callers release their completion lock before touching raw history."""
    try:
        yield
    finally:
        cleanup_replay(step, attempt)
