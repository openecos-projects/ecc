#!/usr/bin/env python

"""
Filelist parsing utilities for handling EDA tool filelist files.

This module provides functions to parse filelist files (commonly used with Verilog/SystemVerilog
tools like Yosys, VCS, etc.) and resolve file paths.

Supported filelist formats:
- Simple file paths (relative or absolute)
- Comments (# or //)
- Empty lines
- Quoted paths
- Compiler directives (+incdir, -y, etc.) are skipped

Example filelist content:
    # RTL sources
    rtl/gcd.v
    rtl/gcd_pkg.v
    /abs/path/module.v
    "path with spaces/file.v"
    +incdir+rtl/include  # Skipped
"""

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

FILELIST_SUFFIXES = {".f", ".fl", ".filelist"}
RTL_SUFFIXES = {".v", ".sv", ".svh", ".vh"}


@dataclass(frozen=True)
class MaterializedFilelist:
    """Explicit filelist freeze plan carrying the filelist path and relative destination maps."""

    path: Path
    source_dests: Mapping[str, str] = field(default_factory=dict)
    incdir_dests: Mapping[str, str] = field(default_factory=dict)


UNSUPPORTED_OPTIONS = {
    "-f": "Recursive filelist files",
    "-v": "Library files",
    "-y": "Library search directories",
}


def resolve_initial_rtl(
    input_filelist: str | Path | None,
    origin_verilog: str | Path | None,
    origin_directory: Path,
) -> Path | None:
    """Resolve the initial RTL input: filelist first, then a single RTL file.

    Mirrors the synthesis input priority (input_filelist over origin_verilog).
    Configured paths win when they exist; otherwise glob the origin directory
    by suffix, since load_workspace drops these attributes for filelist
    inputs. A configured path missing on disk is returned last so
    callers can report it as failed.
    """
    configured = (input_filelist, origin_verilog)
    for candidate in configured:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    files = sorted(path for path in origin_directory.glob("*") if path.is_file())
    for suffixes in (FILELIST_SUFFIXES, RTL_SUFFIXES):
        match = next((path for path in files if path.suffix.lower() in suffixes), None)
        if match:
            return match
    match = next((path for path in files if path.name.endswith(".v.gz")), None)
    if match:
        return match
    return next((Path(candidate) for candidate in configured if candidate), None)


def parse_filelist_content(content: str) -> list[str]:
    """Parse filelist text and return all referenced source file paths."""
    file_paths = []
    for line_num, line in enumerate(content.splitlines(), 1):
        path = _parse_line(line, line_num)
        if path:
            file_paths.append(path)
    return file_paths


def parse_filelist(filelist_path: str) -> list[str]:
    """
    Parse a filelist file and extract all file paths.

    Args:
        filelist_path: Path to the filelist file

    Returns:
        List of file paths (relative or absolute) found in the filelist

    Raises:
        FileNotFoundError: If filelist file doesn't exist
        IOError: If filelist file can't be read

    Example:
        >>> files = parse_filelist("design.f")
        >>> print(files)
        ['rtl/gcd.v', 'rtl/gcd_pkg.v', '/abs/path/module.v']
    """
    if not os.path.exists(filelist_path):
        raise FileNotFoundError(f"Filelist not found: {filelist_path}")

    with open(filelist_path, encoding="utf-8") as f:
        return parse_filelist_content(f.read())


def _parse_line(line: str, line_num: int) -> str | None:
    """
    Parse a single line from the filelist.

    Returns the file path if the line contains one, or None if the line should be skipped.
    Raises ValueError for unsupported options (-f, -v, -y).
    """
    line = line.strip()

    # Skip empty lines and comment lines
    if not line or line.startswith(("#", "//", "`")):
        return None

    # Skip +incdir and other + options
    if line.startswith("+"):
        return None

    # Handle - options
    if line.startswith("-"):
        option = line.split()[0]
        if option in UNSUPPORTED_OPTIONS:
            descriptions = "\n".join(
                f"  {opt}: {desc}" for opt, desc in UNSUPPORTED_OPTIONS.items()
            )
            raise ValueError(
                f"Unsupported filelist option at line {line_num}: '{option}'\n"
                f"The parser does not support:\n"
                f"{descriptions}\n"
                f"Please expand these manually or use a filelist with only direct file paths."
            )
        return None

    # Remove inline comments and matching outer quotes
    line = _remove_inline_comment(line)
    return _unquote_path(line) or None


_RESERVED_SOURCE_PREFIXES = ("+", "-", "`", "#", "//")


def _unquote_path(token: str) -> str:
    """Strip one matching pair of outer single or double quotes from *token*."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _safe_source_spelling(path: str) -> str:
    """Prefix relative paths starting with reserved directive/comment chars with ``./``."""
    if not os.path.isabs(path) and path.startswith(_RESERVED_SOURCE_PREFIXES):
        return f"./{path}"
    return path


def _has_line_break(path: str) -> bool:
    """Whether *path* contains any character that ``str.splitlines()`` splits on."""
    return len(f"x{path}x".splitlines()) > 1


def format_filelist_path(path: str, *, for_incdir: bool = False) -> str:
    """Format *path* so filelist parsers and front ends read it verbatim.

    Raises ``ValueError`` when *path* cannot be unambiguously encoded by the
    supported filelist grammar (line breaks or conflicting single and double
    quotes).
    """
    if _has_line_break(path):
        raise ValueError(f"filelist path cannot contain line breaks: {path!r}")
    if not for_incdir:
        path = _safe_source_spelling(path)
    needs_quote = (
        any(ch.isspace() for ch in path)
        or "#" in path
        or "//" in path
        or "'" in path
        or '"' in path
        or (for_incdir and "+" in path)
    )
    if not needs_quote:
        return path
    if '"' not in path:
        return f'"{path}"'
    if "'" not in path:
        return f"'{path}'"
    raise ValueError(f"filelist path cannot be encoded without conflicting quotes: {path!r}")


def needs_filelist_path_rewrite(raw_entry: str, target_rel: str) -> bool:
    """Whether *raw_entry* must be rewritten to *target_rel* to stay valid in a copied tree."""
    return (
        os.path.isabs(raw_entry)
        or ".." in Path(raw_entry).parts
        or os.path.normpath(raw_entry) != os.path.normpath(target_rel)
    )


def resolve_real_path(path: str, base_dir: str) -> str:
    """Resolve *path* against *base_dir* with OS symlink semantics (follow links before ``..``)."""
    return os.path.realpath(os.path.join(base_dir, path))


def filelist_base_dir(filelist_path: str) -> str:
    """Resolve the real directory containing *filelist_path* with OS symlink semantics."""
    return os.path.dirname(os.path.realpath(filelist_path))


def resolve_entry_path(entry: str, base_dir: str) -> str:
    """Resolve *entry* against *base_dir* with OS parent resolution while keeping leaf alias names.

    Parent symlinks and ``..`` segments are resolved with OS semantics so
    ``link/../top.v`` follows ``link`` before ascending, while a concrete leaf
    symlink such as ``alias.vh -> defs/real.vh`` keeps its named leaf ``alias.vh``.
    """
    trimmed = entry.rstrip(os.sep) if entry != os.sep else entry
    parent, name = os.path.split(trimmed)
    if name in ("", ".", ".."):
        return resolve_real_path(entry, base_dir)
    if os.path.isabs(entry):
        real_parent = os.path.realpath(parent or os.sep)
    else:
        real_parent = resolve_real_path(parent or ".", base_dir)
    return os.path.join(real_parent, name)


def safe_relative_alias(entry: str, base_dir: str, resolved_target: Path) -> str | None:
    """Return normalized relative *entry* when it stays under *base_dir* without escaping.

    Handles both relative entries (such as ``alias/defs.vh`` or ``alias/sub/../defs.vh``)
    and absolute entries rooted under *base_dir* (such as ``/proj/rtl/alias/defs.vh``),
    preserving in-tree directory symlink aliases whenever the derived relative path still
    resolves to *resolved_target*.
    """
    if os.path.isabs(entry):
        real_base = Path(os.path.realpath(base_dir))
        norm_entry = Path(os.path.normpath(entry))
        parts = norm_entry.parts
        candidate: str | None = None
        prefix = Path(parts[0])
        for index in range(len(parts)):
            if index > 0:
                prefix = prefix / parts[index]
            if Path(os.path.realpath(prefix)) == real_base:
                remainder = parts[index + 1 :]
                candidate = "." if not remainder else os.path.join(*remainder)
                break
        if candidate is None:
            return None
        norm = os.path.normpath(candidate)
        if norm == ".." or norm.startswith(f"..{os.sep}"):
            return None
        if Path(resolve_real_path(norm, base_dir)) != resolved_target:
            return None
        return norm
    norm = os.path.normpath(entry)
    if norm == ".." or norm.startswith(f"..{os.sep}"):
        return None
    if Path(resolve_real_path(norm, base_dir)) != resolved_target:
        return None
    return norm


def extract_source_entry(line: str) -> str | None:
    """Return the unquoted source path from one filelist line, or None for directives/comments."""
    stripped = line.strip()
    if not stripped or stripped.startswith(("+", "-", "#", "//", "`")):
        return None
    body, _comment = split_inline_comment(line)
    entry = _unquote_path(body.strip())
    return entry or None


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def walk_include_tree(
    root_dir: Path | str,
    *,
    skip_dirs: Iterable[Path] = (),
) -> list[tuple[Path, Path]]:
    """Walk *root_dir* following directory symlinks, guarding cycles and propagating scan errors.

    Returns ``(source_path, relative_path)`` pairs in deterministic sorted order.
    """
    root_path = Path(root_dir)
    root_real = root_path.resolve()
    skipped = {path.resolve() for path in skip_dirs}
    ancestry: dict[str, frozenset[Path]] = {str(root_path): frozenset({root_real})}
    entries: list[tuple[Path, Path]] = []
    for current, directories, names in os.walk(
        root_path, followlinks=True, onerror=_raise_walk_error
    ):
        entered = ancestry.pop(current, frozenset({Path(current).resolve()}))
        kept: list[str] = []
        for name in sorted(directories):
            child = Path(current) / name
            resolved = child.resolve()
            if resolved in skipped or resolved in entered:
                continue
            kept.append(name)
            ancestry[str(child)] = entered | {resolved}
        directories[:] = kept
        for name in sorted(names):
            source = Path(current) / name
            entries.append((source, source.relative_to(root_path)))
    return entries


def split_inline_comment(line: str, *, allow_plus_delimiter: bool = False) -> tuple[str, str]:
    """Split *line* into ``(body, comment)`` at the first unquoted ``#`` or ``//``.

    Quotes only open at the start of a path token (start of line, after
    whitespace, or after ``+`` when *allow_plus_delimiter* is set), so an
    apostrophe inside an unquoted path (``o'hare.v # rtl``) does not swallow
    a trailing inline comment.
    """
    quote: str | None = None
    at_token_start = True
    index = 0
    length = len(line)
    while index < length:
        ch = line[index]
        if quote is not None:
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch == "#" or (ch == "/" and index + 1 < length and line[index + 1] == "/"):
            return line[:index], line[index:]
        if at_token_start and ch in ("'", '"'):
            quote = ch
            at_token_start = False
        elif ch.isspace() or (allow_plus_delimiter and ch == "+"):
            at_token_start = True
        else:
            at_token_start = False
        index += 1
    return line, ""


def _remove_inline_comment(line: str) -> str:
    """Remove inline comments from a line."""
    body, _comment = split_inline_comment(line)
    return body.strip()


def _split_unquoted_plus(text: str) -> list[str]:
    """Split a ``+incdir+`` argument list on ``+`` outside token-leading quotes."""
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    at_token_start = True
    for ch in text:
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if at_token_start and ch in ("'", '"'):
            quote = ch
            at_token_start = False
            current.append(ch)
            continue
        if ch == "+":
            parts.append("".join(current))
            current = []
            at_token_start = True
            continue
        if not ch.isspace():
            at_token_start = False
        current.append(ch)
    parts.append("".join(current))
    return parts


def _split_line_ending(line: str) -> tuple[str, str]:
    """Split *line* into ``(core, ending)`` matching ``str.splitlines(keepends=True)``."""
    parts = line.splitlines()
    core = parts[0] if parts else ""
    if line.startswith(core):
        return core, line[len(core) :]
    return line, ""


def rewrite_incdir_line(line: str, replacer: Callable[[str], str | None]) -> str:
    """Rewrite one ``+incdir+...`` line (supporting ``+``-separated paths) in place.

    *replacer* receives each unquoted include path and returns either a
    replacement path or ``None`` to leave that segment unchanged. Indentation,
    quoting, inline comments, and line endings are preserved.
    """
    if not line.lstrip().startswith("+incdir+"):
        return line
    core, ending = _split_line_ending(line)
    prefix, _, rest = core.partition("+incdir+")
    body, comment = split_inline_comment(rest, allow_plus_delimiter=True)
    trimmed = body.rstrip(" \t")
    trailing_ws = body[len(trimmed) :]
    changed = False
    rebuilt: list[str] = []
    for part in _split_unquoted_plus(trimmed):
        stripped = part.strip()
        entry = _unquote_path(stripped)
        if not entry:
            if part != stripped:
                changed = True
            rebuilt.append(stripped)
            continue
        replacement = replacer(entry)
        was_quoted = entry != stripped
        if part != stripped:
            changed = True
        if replacement is None:
            formatted = format_filelist_path(entry, for_incdir=True)
            if not was_quoted and formatted != entry:
                changed = True
                rebuilt.append(formatted)
            else:
                rebuilt.append(stripped)
            continue
        changed = True
        formatted = format_filelist_path(replacement, for_incdir=True)
        if was_quoted and stripped[0] not in replacement:
            rebuilt.append(stripped.replace(entry, replacement, 1))
        else:
            rebuilt.append(formatted)
    if not changed:
        return line
    return f"{prefix}+incdir+{'+'.join(rebuilt)}{trailing_ws}{comment}{ending}"


def rewrite_source_line(line: str, replacer: Callable[[str], str | None]) -> str:
    """Rewrite or validate a filelist source path line in place, preserving comments and endings."""
    stripped = line.strip()
    if not stripped or stripped.startswith(("+", "-", "#", "//", "`")):
        return line
    core, ending = _split_line_ending(line)
    body, comment = split_inline_comment(core)
    trimmed = body.strip()
    entry = _unquote_path(trimmed)
    if not entry:
        return line
    replacement = replacer(entry)
    was_quoted = entry != trimmed
    if replacement is None:
        formatted = format_filelist_path(entry)
        if not was_quoted and formatted != entry:
            return f"{body.replace(trimmed, formatted, 1)}{comment}{ending}"
        return line
    safe = _safe_source_spelling(replacement)
    formatted = format_filelist_path(safe)
    if was_quoted and trimmed[0] not in safe:
        updated_body = body.replace(entry, safe, 1)
    else:
        updated_body = body.replace(trimmed, formatted, 1)
    return f"{updated_body}{comment}{ending}"


def rewrite_absolute_entries(content: str) -> str:
    """Rewrite absolute filelist entries to their basenames.

    Workspace creation bundles absolute-entry sources by basename, so a
    packaged filelist must reference those basenames to stay resolvable.
    Other lines (relative paths, comments, directives) are kept verbatim.
    Raises ValueError for unsupported options, like parse_filelist.
    """
    lines = []
    for line_num, line in enumerate(content.splitlines(keepends=True), 1):
        entry = _parse_line(line, line_num)
        if entry is not None and os.path.isabs(entry):
            lines.append(rewrite_source_line(line, lambda e: os.path.basename(e)))
        else:
            lines.append(line)
    return "".join(lines)


def resolve_path(path: str, base_dir: str) -> str:
    """
    Resolve a file path (relative or absolute) based on a base directory.

    Args:
        path: File path (can be relative or absolute)
        base_dir: Base directory to resolve relative paths against

    Returns:
        Absolute path to the file

    Example:
        >>> resolve_path("rtl/gcd.v", "/project")
        '/project/rtl/gcd.v'
        >>> resolve_path("/abs/path/file.v", "/project")
        '/abs/path/file.v'
    """
    if os.path.isabs(path):
        return path
    return os.path.abspath(os.path.join(base_dir, path))


def validate_filelist(filelist_path: str) -> tuple[list[str], list[str]]:
    """
    Validate a filelist by checking if all referenced files exist.

    Args:
        filelist_path: Path to the filelist file

    Returns:
        Tuple of (existing_files, missing_files) where each is a list of file paths

    Example:
        >>> existing, missing = validate_filelist("design.f")
        >>> if missing:
        ...     print(f"Warning: {len(missing)} files not found")
    """
    filelist_dir = filelist_base_dir(filelist_path)
    file_paths = parse_filelist(filelist_path)

    existing_files = []
    missing_files = []

    for file_path in file_paths:
        abs_path = resolve_real_path(file_path, filelist_dir)
        target_list = existing_files if os.path.exists(abs_path) else missing_files
        target_list.append(file_path)

    return existing_files, missing_files


def get_filelist_info(filelist_path: str) -> dict:
    """
    Get detailed information about a filelist and its referenced files.

    Args:
        filelist_path: Path to the filelist file

    Returns:
        Dictionary with filelist information:
        - 'filelist': absolute path to filelist
        - 'base_dir': directory containing filelist
        - 'total_files': total number of files referenced
        - 'existing_files': list of existing files
        - 'missing_files': list of missing files
        - 'file_sizes': dict mapping file paths to sizes in bytes

    Example:
        >>> info = get_filelist_info("design.f")
        >>> print(f"Total: {info['total_files']}, Missing: {len(info['missing_files'])}")
    """
    abs_filelist = os.path.realpath(filelist_path)
    filelist_dir = os.path.dirname(abs_filelist)
    existing_files, missing_files = validate_filelist(filelist_path)

    file_sizes = _compute_file_sizes(existing_files, filelist_dir)

    return {
        "filelist": abs_filelist,
        "base_dir": filelist_dir,
        "total_files": len(existing_files) + len(missing_files),
        "existing_files": existing_files,
        "missing_files": missing_files,
        "file_sizes": file_sizes,
    }


def _compute_file_sizes(file_paths: list[str], base_dir: str) -> dict:
    """Compute file sizes for a list of file paths."""
    file_sizes = {}
    for file_path in file_paths:
        abs_path = resolve_real_path(file_path, base_dir)
        try:
            file_sizes[file_path] = os.path.getsize(abs_path)
        except OSError:
            file_sizes[file_path] = 0
    return file_sizes


def parse_incdir_content(content: str) -> list[str]:
    """Parse ``+incdir+`` directives from filelist text."""
    incdir_paths = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "//", "`")):
            continue
        if line.startswith("+incdir+"):
            incdir_paths.extend(_extract_incdir_paths(line))
    return incdir_paths


def parse_incdir_directives(filelist_path: str) -> list[str]:
    """
    Parse +incdir directives from a filelist file.

    Args:
        filelist_path: Path to the filelist file

    Returns:
        List of include directory paths (relative or absolute) extracted from +incdir directives

    Raises:
        FileNotFoundError: If filelist file doesn't exist

    Example:
        >>> dirs = parse_incdir_directives("design.f")
        >>> print(dirs)
        ['./', './include', '../common/headers']
    """
    if not os.path.exists(filelist_path):
        raise FileNotFoundError(f"Filelist not found: {filelist_path}")

    with open(filelist_path, encoding="utf-8") as f:
        return parse_incdir_content(f.read())


def _extract_incdir_paths(line: str) -> list[str]:
    """Extract one or more ``+``-separated paths from a ``+incdir+`` directive."""
    rest = line.removeprefix("+incdir+")
    body, _comment = split_inline_comment(rest, allow_plus_delimiter=True)
    return [
        cleaned for part in _split_unquoted_plus(body) if (cleaned := _unquote_path(part.strip()))
    ]


_MAX_DISAMBIGUATION_SUFFIX = 99


def disambiguate_name(base_name: str, abs_path: str, taken: set[str], *, kind: str) -> str:
    """Return *base_name* if free in *taken*, else disambiguate via parent dir name."""
    if base_name not in taken:
        return base_name
    parent = os.path.basename(os.path.dirname(abs_path))
    candidate = f"{parent}_{base_name}" if parent else base_name
    suffix = 2
    while candidate in taken:
        candidate = f"{parent}_{suffix}_{base_name}" if parent else f"_{suffix}_{base_name}"
        suffix += 1
        if suffix > _MAX_DISAMBIGUATION_SUFFIX:
            raise ValueError(f"filelist {kind} collide on basename {base_name}: {abs_path}")
    return candidate
