"""On-disk upstream provenance shared by workspace loading and fork/signoff."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.utility import json_read, json_write

UPSTREAM_PROVENANCE_FILENAME = "upstream_provenance.json"
UPSTREAM_PROVENANCE_SCHEMA_VERSION = 1


def upstream_provenance_path(workspace_dir: Path | str) -> Path:
    return Path(workspace_dir) / "home" / UPSTREAM_PROVENANCE_FILENAME


def read_upstream_provenance(workspace_dir: Path | str) -> dict[str, Any] | None:
    path = upstream_provenance_path(workspace_dir)
    if not path.is_file():
        return None
    data = json_read(path)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != UPSTREAM_PROVENANCE_SCHEMA_VERSION
    ):
        return None
    return data


def write_upstream_provenance(workspace_dir: Path | str, payload: Mapping[str, Any]) -> None:
    path = upstream_provenance_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(path, dict(payload)):
        raise OSError(f"Failed to write upstream provenance: {path}")
