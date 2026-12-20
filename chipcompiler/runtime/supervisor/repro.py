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

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.runtime.protocol import CONTRACTS
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.runtime.supervisor.validation import compute_tool_binary_sha256

_REPRO_SCHEMA_PATH = (CONTRACTS / "repro-manifest.v1.schema.json").resolve()
_REQUIRED_REPRO_KEYS = frozenset(
    {
        "schema_version",
        "attempt_id",
        "invocation_id",
        "fingerprint",
        "runtime_identity",
        "inputs",
        "invocation_template",
    }
)
_REQUIRED_RUNTIME_KEYS = frozenset(
    {"step_id", "step_kind", "capability", "tool_id", "tool_version", "tool_artifact_sha256"}
)


_LOCKED_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "PWD",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
    }
)


def _snapshot_workspace_state(workspace_dir: Path) -> str:
    """Compute a deterministic content+structure SHA-256 digest of workspace files (P1-N06)."""
    if not workspace_dir.is_dir():
        return ""
    h = hashlib.sha256()
    root = workspace_dir.resolve()
    for p in sorted(root.rglob("*")):
        try:
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            if p.is_symlink():
                target = os.readlink(p)
                h.update(f"L:{rel}:{st.st_mode}:{target}\n".encode())
            elif p.is_file():
                fh = hashlib.sha256()
                with p.open("rb") as fp:
                    while True:
                        chunk = fp.read(65536)
                        if not chunk:
                            break
                        fh.update(chunk)
                h.update(f"F:{rel}:{st.st_mode}:{st.st_size}:{fh.hexdigest()}\n".encode())
            else:
                h.update(f"D:{rel}:{st.st_mode}\n".encode())
        except OSError:
            continue
    return h.hexdigest()


def _validate_repro_manifest(manifest: dict[str, Any]) -> None:
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema_version")) is not int
        or manifest.get("schema_version") != 1
    ):
        raise WorkspaceError(
            "contract.incompatible_schema",
            f"Unsupported repro manifest schema_version={manifest.get('schema_version')!r}.",
            category="contract",
            exit_code=23,
        )
    # P1-05 / P1-N06: Enforce full zero-dependency structural validation even when jsonschema is
    # absent!
    missing = _REQUIRED_REPRO_KEYS - set(manifest.keys())
    if missing:
        raise WorkspaceError(
            "contract.incompatible_schema",
            f"repro-manifest.v1.json missing required keys: {sorted(missing)}",
            category="contract",
            exit_code=23,
        )
    for skey in ("attempt_id", "invocation_id", "fingerprint"):
        if not isinstance(manifest.get(skey), str) or not str(manifest.get(skey)).strip():
            raise WorkspaceError(
                "contract.incompatible_schema",
                f"repro-manifest.v1.json '{skey}' must be a non-empty string.",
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
    for rkey in _REQUIRED_RUNTIME_KEYS:
        if not isinstance(rt.get(rkey), str):
            raise WorkspaceError(
                "contract.incompatible_schema",
                f"repro-manifest.v1.json runtime_identity.{rkey} must be a string.",
                category="contract",
                exit_code=23,
            )
    tpl = manifest.get("invocation_template")
    if (
        not isinstance(tpl, dict)
        or not isinstance(tpl.get("argv_redacted"), list)
        or not tpl["argv_redacted"]
        or not all(isinstance(tok, str) for tok in tpl["argv_redacted"])
    ):
        raise WorkspaceError(
            "contract.incompatible_schema",
            "repro-manifest.v1.json invocation_template.argv_redacted "
            "must be a non-empty list of strings.",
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

    # Verify input_manifest_sha256 matches upstream_generation_ids AND validate any declared input
    # file digests!
    inputs = manifest.get("inputs")
    if not isinstance(inputs, dict):
        raise WorkspaceError(
            "contract.incompatible_schema",
            "repro-manifest.v1.json inputs must be an object.",
            category="contract",
            exit_code=23,
        )
    upstream = inputs.get("upstream_generation_ids")
    expected_input_sha = inputs.get("input_manifest_sha256")
    if (
        not isinstance(upstream, dict)
        or not isinstance(expected_input_sha, str)
        or len(expected_input_sha) != 64
        or not all(c in "0123456789abcdefABCDEF" for c in expected_input_sha)
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            "repro-manifest inputs must carry upstream_generation_ids "
            "and 64-hex input_manifest_sha256.",
            category="contract",
            exit_code=23,
        )
    computed = hashlib.sha256(json.dumps(upstream, sort_keys=True).encode("utf-8")).hexdigest()
    if computed != expected_input_sha.lower():
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            "repro-manifest input_manifest_sha256 digest mismatch.",
            category="contract",
            exit_code=23,
        )


def _verify_declared_input_files(workspace_dir: Path, inputs: dict[str, Any]) -> None:
    """Verify actual content SHA-256 of any declared input files in `inputs.files` /
    `inputs.input_files` (P1-05).
    """
    ws_resolved = workspace_dir.resolve()
    declared = (
        inputs.get("files") if isinstance(inputs.get("files"), dict) else inputs.get("input_files")
    )
    if not isinstance(declared, dict):
        return
    for rel_str, expected_sha in declared.items():
        if (
            not isinstance(rel_str, str)
            or not isinstance(expected_sha, str)
            or len(expected_sha) != 64
        ):
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Invalid input file digest entry in repro manifest: {rel_str!r}",
                category="contract",
                exit_code=23,
            )
        candidate = (ws_resolved / rel_str).resolve()
        if candidate != ws_resolved and ws_resolved not in candidate.parents:
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Declared input file escapes workspace boundary: {rel_str}",
                category="validation",
            )
        if not candidate.is_file():
            raise WorkspaceError(
                "artifact.missing",
                f"Declared repro input file is missing: {rel_str}",
                category="contract",
                exit_code=23,
            )
        actual_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
        if actual_sha != expected_sha.lower():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Declared repro input file digest mismatch for '{rel_str}': "
                f"expected={expected_sha}, actual={actual_sha}",
                category="contract",
                exit_code=23,
            )


def _is_path_inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _validate_and_expand_token(
    tok: str,
    *,
    is_executable: bool,
    ws_resolved: Path,
    sb_resolved: Path,
) -> str:
    """Expand `<cwd>` and reject paths targeting workspace or escaping sandbox (P1-N06)."""

    def _check_part(raw_part: str, expanded_part: str) -> None:
        if is_executable:
            return
        ws_str = str(ws_resolved)
        if ws_str and ws_str in expanded_part:
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Repro argv argument references original workspace path: {raw_part}",
                category="validation",
            )
        had_cwd = "<cwd>" in raw_part
        looks_like_path = (
            had_cwd
            or "/" in expanded_part
            or "\\" in expanded_part
            or expanded_part in {".", ".."}
            or expanded_part.startswith("./")
            or expanded_part.startswith("../")
        )
        if not looks_like_path:
            return
        p = Path(expanded_part)
        normalized = p.resolve() if p.is_absolute() else (sb_resolved / p).resolve()
        if _is_path_inside(normalized, ws_resolved):
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Normalized repro argv path '{normalized}' "
                f"targets original workspace '{ws_resolved}'",
                category="validation",
            )
        if (had_cwd or ".." in raw_part.split("/") or not p.is_absolute()) and not _is_path_inside(
            normalized, sb_resolved
        ):
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Normalized repro argv path '{normalized}' "
                f"escapes isolated sandbox '{sb_resolved}'",
                category="validation",
            )

    expanded = tok.replace("<cwd>", str(sb_resolved))
    if not is_executable and tok.startswith("-") and "=" in tok:
        flag, raw_val = tok.split("=", 1)
        exp_val = raw_val.replace("<cwd>", str(sb_resolved))
        _check_part(raw_val, exp_val)
        return f"{flag}={exp_val}"
    _check_part(tok, expanded)
    return expanded


def find_repro_manifest(
    workspace_dir: Path,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
) -> Path | None:
    """Locate repro-manifest.v1.json for *attempt_id* across step quarantine directories."""
    candidates = sorted(
        workspace_dir.glob(f"*/.quarantine/{attempt_id}/repro/repro-manifest.v1.json")
    )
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
            f"Repro sandbox directory '{sb_resolved}' "
            f"must be strictly outside workspace '{ws_resolved}'.",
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

    # P1-05 / P1-N06: Strictly bind requested attempt_id (and invocation_id) to manifest identity!
    if str(manifest["attempt_id"]) != str(attempt_id):
        raise WorkspaceError(
            "repro.identity_mismatch",
            f"Requested attempt_id='{attempt_id}' "
            f"does not match manifest attempt_id='{manifest['attempt_id']}'.",
            category="contract",
            exit_code=23,
        )
    if invocation_id is not None and str(manifest["invocation_id"]) != str(invocation_id):
        raise WorkspaceError(
            "repro.identity_mismatch",
            f"Requested invocation_id='{invocation_id}' "
            f"does not match manifest invocation_id='{manifest['invocation_id']}'.",
            category="contract",
            exit_code=23,
        )
    _verify_declared_input_files(workspace_dir, manifest["inputs"])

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

    # Materialize sandbox-scoped argv and verify EVERY normalized path stays isolated from live
    # workspace (P1-N06).
    ws_resolved = workspace_dir.resolve()
    sb_resolved = sandbox_dir.resolve()
    resolved_argv = tuple(
        _validate_and_expand_token(
            tok,
            is_executable=(idx == 0),
            ws_resolved=ws_resolved,
            sb_resolved=sb_resolved,
        )
        for idx, tok in enumerate(argv_template)
    )

    # P1-N06: Build sanitized minimal environment where controlled sandbox vars ALWAYS take
    # precedence
    # over manifest env_whitelist (env_whitelist can NEVER overwrite HOME/TMPDIR/PATH or reference
    # workspace!).
    ws_str = str(ws_resolved)
    filtered_whitelist: dict[str, str] = {}
    for k, v in dict((manifest.get("inputs") or {}).get("env_whitelist") or {}).items():
        key_str = str(k)
        val_str = str(v)
        if key_str.upper() in _LOCKED_ENV_KEYS:
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Repro env_whitelist is forbidden from overriding "
                f"controlled environment key '{key_str}'.",
                category="validation",
            )
        if ws_str and ws_str in val_str:
            raise WorkspaceError(
                "repro.sandbox_not_isolated",
                f"Repro env_whitelist key '{key_str}' references original workspace path.",
                category="validation",
            )
        filtered_whitelist[key_str] = val_str
    sanitized_env = {
        **filtered_whitelist,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(sb_resolved),
        "TMPDIR": str(sb_resolved),
        "TEMP": str(sb_resolved),
        "TMP": str(sb_resolved),
        "PWD": str(sb_resolved),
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
            upstream_generation_ids=dict(
                (manifest.get("inputs") or {}).get("upstream_generation_ids") or {}
            ),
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
