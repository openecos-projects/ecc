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
from pathlib import Path

FILELIST_SUFFIXES = {".f", ".fl", ".filelist"}
RTL_SUFFIXES = {".v", ".sv", ".svh", ".vh"}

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

    file_paths = []

    with open(filelist_path, encoding="utf-8") as f:
        for line_num, line in enumerate(f, 1):
            path = _parse_line(line, line_num)
            if path:
                file_paths.append(path)

    return file_paths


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

    # Remove inline comments and quotes
    line = _remove_inline_comment(line)
    return line.strip("\"'") or None


def _remove_inline_comment(line: str) -> str:
    """Remove inline comments from a line."""
    for marker in ("#", "//"):
        if marker in line:
            line = line[: line.index(marker)].strip()
    return line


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
            lines.append(line.replace(entry, os.path.basename(entry), 1))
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
    filelist_dir = os.path.dirname(os.path.abspath(filelist_path))
    file_paths = parse_filelist(filelist_path)

    existing_files = []
    missing_files = []

    for file_path in file_paths:
        abs_path = resolve_path(file_path, filelist_dir)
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
    abs_filelist = os.path.abspath(filelist_path)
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
        abs_path = resolve_path(file_path, base_dir)
        try:
            file_sizes[file_path] = os.path.getsize(abs_path)
        except OSError:
            file_sizes[file_path] = 0
    return file_sizes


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

    incdir_paths = []

    with open(filelist_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()

            if not line or line.startswith(("#", "//", "`")):
                continue

            if line.startswith("+incdir+"):
                path = _extract_incdir_path(line)
                if path:
                    incdir_paths.append(path)

    return incdir_paths


def _extract_incdir_path(line: str) -> str:
    """Extract path from +incdir+ directive, handling comments and quotes."""
    path = line.removeprefix("+incdir+")
    path = _remove_inline_comment(path).strip()
    return path.strip("\"'") or ""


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
