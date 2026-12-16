"""Read and split DEF text for the KLayout steps: plain or gzipped, ``#`` comments removed."""

import re
from pathlib import Path

from chipcompiler.utility.gzip import read_text_maybe_gzip


def strip_def_comments(text: str) -> str:
    """Drop DEF ``#`` comments (to end of line); an escaped ``\\#`` stays part of a name."""
    return re.sub(r"(?<!\\)#[^\n]*", "", text)


def read_def_text(path: Path) -> str:
    """The DEF at *path* with comments removed; gzip is detected by content, not suffix."""
    return strip_def_comments(read_text_maybe_gzip(path, errors="replace"))


def unescape_def_name(token: str) -> str:
    """Normalize DEF backslash-escaped identifiers (e.g. ``a\\[0\\]`` -> ``a[0]``)."""
    out = re.sub(r"\\([^\s])", r"\1", token)
    return out.strip()


def extract_def_section(def_text: str, section: str) -> str:
    """Return the body between ``<SECTION> <N> ;`` and ``END <SECTION>``, comments removed."""
    pattern = re.compile(
        rf"^\s*{section}\s+\d+\s*;(.*?)^\s*END\s+{section}\b",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(strip_def_comments(def_text))
    return match.group(1) if match else ""


def split_def_statements(section_body: str) -> list[str]:
    """Split a DEF section body into ``;``-terminated statements.

    Comments are removed before splitting, so a ``;`` inside a comment never
    ends a statement.
    """
    statements: list[str] = []
    for chunk in strip_def_comments(section_body).split(";"):
        cleaned = chunk.strip()
        if cleaned.startswith("-"):
            statements.append(cleaned)
    return statements
