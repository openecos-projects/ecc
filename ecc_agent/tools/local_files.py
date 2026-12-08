"""List, read, and atomically edit guarded project text files."""

import fcntl
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard

from .source_text import (
    MAX_TEXT_BYTES,
    TEXT_SUFFIXES,
    checked_digest,
    patch_input,
    prepare_patch,
    source_path,
    text_slice,
    validate_text,
)

_SKIP = {
    ".git",
    "work",
    "workspaces",
    ".ecc",
    ".ecc_agent_tuning",
    ".ecc-agent-sim",
    ".web-sim",
    "node_modules",
    "__pycache__",
}


def walk_files(guard: PathGuard, directory: Path) -> Iterator[Path]:
    for root, dirs, names in os.walk(directory):
        folder = guard.resolve_unlinked(root)
        dirs[:] = sorted(name for name in dirs if not (folder / name).is_symlink())
        dirs[:] = [name for name in dirs if name not in _SKIP]
        for name in sorted(names):
            path = folder / name
            if not path.is_symlink() and path.is_file():
                yield guard.resolve_unlinked(path)


def read_text(path: Path) -> str:
    if not path.is_file():
        raise ToolError("Expected an existing regular text file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_TEXT_BYTES + 1)
    if len(raw) > MAX_TEXT_BYTES:
        raise ToolError("Source file exceeds the text size limit")
    try:
        return validate_text(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ToolError("Expected a UTF-8 text file") from None


def file_list(guard: PathGuard, args: Arguments) -> Arguments:
    root = guard.allowed_root
    prefix = args.get("prefix", "")
    guard.resolve_unlinked(prefix)
    limit = min(args.get("maxResults", 100), 1000)
    query = args.get("query", "").casefold()
    results: list[str | Arguments] = []
    for path in walk_files(guard, root):
        relative = path.relative_to(root).as_posix()
        if not relative.startswith(prefix) or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        entries: Iterator[str | Arguments]
        if query:
            try:
                lines = read_text(path).splitlines()
            except (OSError, ToolError):
                continue
            entries = (
                {"path": relative, "line": number, "text": line[:400]}
                for number, line in enumerate(lines, 1)
                if query in line.casefold()
            )
        else:
            entries = iter((relative,))
        for entry in entries:
            if len(results) == limit:
                return {"matches" if query else "files": results, "truncated": True}
            results.append(entry)
    return {"matches" if query else "files": results, "truncated": False}


def file_read(guard: PathGuard, args: Arguments) -> Arguments:
    path = source_path(args["path"])
    return text_slice(path, read_text(guard.resolve_unlinked(path)), args)


def file_patch(guard: PathGuard, args: Arguments) -> Arguments:
    path, full = patch_input(args)
    destination = guard.resolve_unlinked(path)
    # Atomic replacement changes the inode. Lock its stable parent so concurrent
    # MCP writers cannot both validate the same base before replacing the file.
    directory = os.open(destination.parent, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        destination = guard.resolve_unlinked(path)
        exists = destination.exists()
        current = read_text(destination) if exists or not full else ""
        content, result = prepare_patch(path, args, current)
        if args.get("dryRun"):
            return result
        mode = stat.S_IMODE(destination.stat().st_mode) if exists else None
        write_atomic(guard, destination, content, mode=mode, expected=args.get("baseSha256"))
        return result
    finally:
        os.close(directory)


def write_atomic(
    guard: PathGuard,
    path: Path,
    content: str,
    *,
    mode: int | None = None,
    expected: str | None = None,
) -> None:
    destination = guard.resolve_unlinked(path)
    descriptor, name = tempfile.mkstemp(dir=destination.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content.encode("utf-8"))
        if mode is not None:
            staged.chmod(mode)
        destination = guard.resolve_unlinked(destination)
        if expected is not None:
            checked_digest(read_text(destination) if destination.exists() else "", expected)
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
