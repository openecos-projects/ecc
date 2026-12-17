"""Read DEF text for the KLayout steps: plain or gzipped, ``#`` comments removed."""

import re
from pathlib import Path

from chipcompiler.utility.gzip import read_text_maybe_gzip


def strip_def_comments(text: str) -> str:
    """Drop DEF ``#`` comments (to end of line); an escaped ``\\#`` stays part of a name."""
    return re.sub(r"(?<!\\)#[^\n]*", "", text)


def read_def_text(path: Path) -> str:
    """The DEF at *path* with comments removed; gzip is detected by content, not suffix."""
    return strip_def_comments(read_text_maybe_gzip(path, errors="replace"))
