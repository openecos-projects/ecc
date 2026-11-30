"""Bound completed Replay history while protecting current and the latest predecessor."""

import json
import logging
import re
import shutil

from chipcompiler.tools.replay_storage import read_pointer, within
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
            retired.extend(
                path
                for path in garbage.iterdir()
                if path.is_dir()
                and not path.is_symlink()
                and re.fullmatch(r"[0-9a-f]{32}", path.name)
            )
            keep = {path for path in candidates if path.name == current.get("attempt_id")}
            if completed:
                keep.add(completed[0][1])
            for path in keep:
                capture = path / "capture"
                if not capture.is_symlink() and capture.is_dir():
                    retired.append(capture)
            for path in candidates - keep:
                destination = garbage / path.name
                if destination.is_symlink() or destination.exists():
                    continue
                path.rename(destination)
                retired.append(destination)
        # Large deletions never hold the publication lock. Open viewers reject
        # a changed current pointer before seeking into an older recording.
        for path in retired:
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
    except (OSError, ValueError):
        logger.warning("Replay history cleanup deferred", exc_info=True)
