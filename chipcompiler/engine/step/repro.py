"""Deterministic bug reproduction runner (`ecc repro <attempt_id>`).

Strictly isolated from ECC's visual layout playback module (`chipcompiler/replay/`).
Hardened per P1-05 & P1-N06:
- Validates `repro-manifest.v1.json` against frozen `repro-manifest.v1.schema.json`.
- Verifies input manifest digest, tool binary SHA-256, and sandbox directory isolation
  (sandbox_dir must NEVER reside inside the original workspace_dir!).
- `dry_run=True` performs ZERO filesystem writes anywhere.
- `dry_run=False` actually executes the invocation inside the isolated sandbox via
  `ProcessManagedToolRunner`, capturing real exit/signal/termination evidence while leaving
  the original workspace bit-for-bit untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.step.managed import (
    InvocationSpec,
    ProcessManagedToolRunner,
    compute_tool_binary_sha256,
)

_REPRO_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "contracts" / "repro-manifest.v1.schema.json"
_REQUIRED_REPRO_KEYS = frozenset(
    {"schema_version", "attempt_id", "invocation_id", "fingerprint", "runtime_identity", "inputs", "invocation_template"}
)
_REQUIRED_RUNTIME_KEYS = frozenset(
    {"step_id", "step_kind", "capability", "tool_id", "tool_version", "tool_artifact_sha256"}
)


def _snapshot_workspace_state(workspace_dir: Path) -> str:
    """Compute a deterministic digest of workspace files (rel_path, size, mtime_ns) to prove zero mutation (P1-N06)."""
    if not workspace_dir.is_dir():
        return ""
    h = hashlib.sha256()
    root = workspace_dir.resolve()
    for p in sorted(root.rglob("*")):
        try:
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            h.update(f"{rel}:{st.st_mode}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()


def _validate_repro_manifest(manifest: dict[str, Any]) -> None:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise WorkspaceError(
            "contract.incompatible_schema",
            f"Unsupported repro manifest schema_version={manifest.get('schema_version')!r}.",
            category="contract",
            exit_code=23,
        )
    # P1-05 / P1-N06: Enforce zero-dependency structural validation even when jsonschema is absent!
    missing = _REQUIRED_REPRO_KEYS - set(manifest.keys())
    if missing:
        raise WorkspaceError(
            "contract.incompatible_schema",
            f"repro-manifest.v1.json missing required keys: {sorted(missing)}",
            category="contract",
            exit_code=23,
        )
    rt = manifest.get("runtime_identity")
    if not isinstance(rt, dict) or not _REQUIRED_RUNTIME_KEYS.issubset(rt.keys()):
        raise WorkspaceError(
            "contract.incompatible_schema",
            "repro-manifest.v1.json runtime_identity missing required fields.",
            category="contract",
            exit_code=23,
        )
    tpl = manifest.get("invocation_template")
    if not isinstance(tpl, dict) or not isinstance(tpl.get("argv_redacted"), list) or not tpl["argv_redacted"]:
        raise WorkspaceError(
            "contract.incompatible_schema",
            "repro-manifest.v1.json invocation_template.argv_redacted must be a non-empty list.",
            category="contract",
            exit_code=23,
        )
    if _REPRO_SCHEMA_PATH.is_file():
        try:
            from jsonschema import Draft202012Validator

            schema = json.loads(_REPRO_SCHEMA_PATH.read_text(encoding="utf-8"))
            errs = list(Draft202012Validator(schema).iter_errors(manifest))
            if errs:
                raise WorkspaceError(
                    "contract.incompatible_schema",
                    f"repro-manifest.v1.json failed schema validation: {errs[0].message}",
                    category="contract",
                    exit_code=23,
                )
        except ImportError:
            pass

    # Verify input_manifest_sha256 matches upstream_generation_ids AND any referenced input files!
    inputs = manifest.get("inputs") or {}
    upstream = inputs.get("upstream_generation_ids")
    expected_input_sha = inputs.get("input_manifest_sha256")
    if not isinstance(upstream, dict) or not isinstance(expected_input_sha, str) or len(expected_input_sha) != 64:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            "repro-manifest inputs must carry upstream_generation_ids and 64-hex input_manifest_sha256.",
            category="contract",
            exit_code=23,
        )
    computed = hashlib.sha256(json.dumps(upstream, sort_keys=True).encode("utf-8")).hexdigest()
    if computed != expected_input_sha:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            "repro-manifest input_manifest_sha256 digest mismatch.",
            category="contract",
            exit_code=23,
        )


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


def _assert_sandbox_isolated(workspace_dir: Path, sandbox_dir: Path) -> None:
    ws_resolved = workspace_dir.resolve()
    sb_resolved = sandbox_dir.resolve()
    if sb_resolved == ws_resolved or ws_resolved in sb_resolved.parents:
        raise WorkspaceError(
            "repro.sandbox_not_isolated",
            f"Repro sandbox directory '{sb_resolved}' must be strictly outside workspace '{ws_resolved}'.",
            category="validation",
        )


def run_repro(
    workspace_dir: Path,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
    out_dir: Path | None = None,
    dry_run: bool = False,
    verify_tool_digest: bool = True,
) -> dict[str, Any]:
    manifest_path = find_repro_manifest(workspace_dir, attempt_id, invocation_id=invocation_id)
    if manifest_path is None:
        raise WorkspaceError(
            "repro.manifest_not_found",
            f"No repro-manifest.v1.json found for attempt '{attempt_id}' under {workspace_dir}.",
            category="validation",
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    _validate_repro_manifest(manifest)

    runtime_id = manifest["runtime_identity"]
    template = manifest["invocation_template"]
    argv_template: list[str] = list(template.get("argv_redacted") or [])
    if not argv_template:
        raise WorkspaceError(
            "repro.invalid_manifest",
            "repro-manifest invocation_template.argv_redacted cannot be empty.",
            category="contract",
            exit_code=23,
        )

    # Verify tool binary digest matches recorded runtime_identity.tool_artifact_sha256 (P1-N06)
    recorded_tool_sha = str(runtime_id.get("tool_artifact_sha256") or "")
    actual_tool_sha = compute_tool_binary_sha256(argv_template[0])
    tool_digest_matched = (not recorded_tool_sha) or (actual_tool_sha == recorded_tool_sha)
    if verify_tool_digest and recorded_tool_sha and not tool_digest_matched:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Tool binary digest mismatch for '{argv_template[0]}': "
            f"expected={recorded_tool_sha}, actual={actual_tool_sha}.",
            category="contract",
            exit_code=23,
        )

    if out_dir is not None:
        _assert_sandbox_isolated(workspace_dir, out_dir)

    # P1-N06: dry_run writes ZERO files anywhere!
    if dry_run:
        return {
            "status": "dry_run",
            "attempt_id": manifest["attempt_id"],
            "invocation_id": manifest["invocation_id"],
            "fingerprint": manifest["fingerprint"],
            "runtime_identity": runtime_id,
            "manifest_path": str(manifest_path),
            "sandbox_dir": str(out_dir) if out_dir is not None else None,
            "tool_digest_matched": tool_digest_matched,
            "argv_preview": argv_template,
            "workspace_mutated": False,
        }

    sandbox_dir = out_dir or Path(tempfile.mkdtemp(prefix=f"ecc-repro-{attempt_id}-"))
    _assert_sandbox_isolated(workspace_dir, sandbox_dir)
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    (sandbox_dir / "repro-manifest.v1.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    # Materialize sandbox-scoped argv and verify NO argument points back into the live workspace (P1-N06).
    ws_str = str(workspace_dir.resolve())
    resolved_argv_list: list[str] = []
    for idx, tok in enumerate(argv_template):
        if tok.startswith("<cwd>"):
            resolved_argv_list.append(str(sandbox_dir) + tok[len("<cwd>") :])
        else:
            if idx > 0 and ws_str and ws_str in tok:
                raise WorkspaceError(
                    "repro.sandbox_not_isolated",
                    f"Repro argv argument references original workspace path: {tok}",
                    category="validation",
                )
            resolved_argv_list.append(tok)
    resolved_argv = tuple(resolved_argv_list)

    # P1-N06: Build sanitized minimal environment from whitelist + minimal PATH (never inherit ambient secrets!).
    env_whitelist = {
        str(k): str(v)
        for k, v in dict((manifest.get("inputs") or {}).get("env_whitelist") or {}).items()
    }
    sanitized_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(sandbox_dir),
        "TMPDIR": str(sandbox_dir),
        **env_whitelist,
    }

    before_ws_digest = _snapshot_workspace_state(workspace_dir)
    runner = ProcessManagedToolRunner()
    report = runner.invoke(
        InvocationSpec(
            argv=resolved_argv,
            cwd=sandbox_dir,
            step_id=str(runtime_id["step_id"]),
            step_kind=str(runtime_id["step_kind"]),
            capability=str(runtime_id["capability"]),
            tool_id=str(runtime_id["tool_id"]),
            tool_version=str(runtime_id["tool_version"]),
            attempt_id=f"repro_{manifest['attempt_id']}",
            invocation_id=str(manifest["invocation_id"]),
            pass_id=str(runtime_id.get("pass_id") or "main"),
            env=sanitized_env,
            inherit_env=False,
            log_dir=sandbox_dir / "logs",
            quarantine_dir=sandbox_dir / ".quarantine",
            upstream_generation_ids=dict((manifest.get("inputs") or {}).get("upstream_generation_ids") or {}),
            backend=str(runtime_id.get("backend") or "cpu"),
            seed=int(runtime_id.get("seed", 0)),
            threads=int(runtime_id.get("threads", 1)),
        )
    )
    after_ws_digest = _snapshot_workspace_state(workspace_dir)
    workspace_mutated = before_ws_digest != after_ws_digest

    return {
        "status": "reproduced" if (report.raw_returncode != 0 or report.timed_out) else "passed",
        "attempt_id": manifest["attempt_id"],
        "invocation_id": manifest["invocation_id"],
        "fingerprint": manifest["fingerprint"],
        "runtime_identity": runtime_id,
        "manifest_path": str(manifest_path),
        "sandbox_dir": str(sandbox_dir),
        "tool_digest_matched": tool_digest_matched,
        "raw_returncode": report.raw_returncode,
        "signal_number": report.signal_number,
        "signal_name": report.signal_name,
        "timed_out": report.timed_out,
        "termination_record_path": str(report.termination_record_path),
        "workspace_mutated": workspace_mutated,
    }
