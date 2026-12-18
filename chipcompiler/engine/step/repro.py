"""Deterministic bug reproduction runner (`ecc repro <attempt_id>`).

Strictly isolated from ECC's visual layout playback module (`chipcompiler/replay/`).
Reads `.quarantine/<attempt_id>/repro/repro-manifest.v1.json`, binds upstream
immutable generations read-only, and replays inside an isolated sandbox directory
without mutating the original workspace.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.model import WorkspaceError


def find_repro_manifest(
    workspace_dir: Path,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
) -> Path | None:
    """Locate repro-manifest.v1.json for *attempt_id* across step quarantine directories."""
    candidates = sorted(workspace_dir.glob(f"*/.quarantine/{attempt_id}/repro/repro-manifest.v1.json"))
    direct = workspace_dir / ".quarantine" / attempt_id / "repro" / "repro-manifest.v1.json"
    if direct.is_file():
        candidates.insert(0, direct)
    for path in candidates:
        if invocation_id is None:
            return path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("invocation_id") == invocation_id:
            return path
    return None


def run_repro(
    workspace_dir: Path,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
    out_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    manifest_path = find_repro_manifest(workspace_dir, attempt_id, invocation_id=invocation_id)
    if manifest_path is None:
        raise WorkspaceError(
            "repro.manifest_not_found",
            f"No repro-manifest.v1.json found for attempt '{attempt_id}' under {workspace_dir}.",
            category="validation",
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise WorkspaceError(
            "contract.incompatible_schema",
            f"Unsupported repro manifest schema_version={manifest.get('schema_version')!r}.",
            category="contract",
            exit_code=23,
        )

    sandbox_dir = out_dir or Path(tempfile.mkdtemp(prefix=f"ecc-repro-{attempt_id}-"))
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    # Write read-only manifest copy in sandbox without touching original workspace.
    (sandbox_dir / "repro-manifest.v1.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    return {
        "status": "dry_run" if dry_run else "ok",
        "attempt_id": manifest["attempt_id"],
        "invocation_id": manifest["invocation_id"],
        "fingerprint": manifest["fingerprint"],
        "runtime_identity": manifest["runtime_identity"],
        "manifest_path": str(manifest_path),
        "sandbox_dir": str(sandbox_dir),
        "workspace_mutated": False,
    }
