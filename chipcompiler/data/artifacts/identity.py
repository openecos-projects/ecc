"""Streaming SHA-256 identities for files and frozen workspace inputs."""

import hashlib
from pathlib import Path


def file_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def design_input_fingerprints(project: Path, workspace: Path) -> dict[str, str]:
    """SHA-256 of every design input the workspace was created from (``origin/``).

    The RTL and timing files stay out of the package; their fingerprints tell
    two packages with the same configuration and different sources apart.
    """
    origin = workspace / "origin"
    if not origin.is_dir():
        return {}
    return {
        safe_relative(project, path): file_fingerprint(path)
        for path in sorted(origin.rglob("*"))
        if path.is_file()
    }
