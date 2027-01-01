"""On-disk upstream provenance shared by workspace loading and fork/signoff."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.utility import json_read, json_write

UPSTREAM_PROVENANCE_FILENAME = "upstream_provenance.json"
UPSTREAM_PROVENANCE_SCHEMA_VERSION = 1


def bounded_origin(provenance: dict[str, Any]) -> dict[str, Any] | None:
    """Recover the frozen handoff, excluding later continuations and their restart inputs."""
    if provenance.get("mode") == "bounded":
        return provenance
    origin = provenance.get("bounded_origin")
    if isinstance(origin, dict) and origin.get("mode") == "bounded":
        return origin
    # Legacy continuations only recorded the bounded hop.
    chain = provenance.get("lineage_chain") or []
    for index in reversed(range(len(chain))):
        hop = chain[index]
        if isinstance(hop, Mapping) and hop.get("mode") == "bounded" and hop.get("workspace_id"):
            return {
                "schema_version": UPSTREAM_PROVENANCE_SCHEMA_VERSION,
                "mode": "bounded",
                "source_workspace_id": hop["workspace_id"],
                "source_workspace_path": hop.get("workspace_path"),
                "branch_step": hop.get("branch_step"),
                "lineage_chain": chain[: index + 1],
                "inherited_steps": provenance.get("inherited_steps", {}),
            }
    return None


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
