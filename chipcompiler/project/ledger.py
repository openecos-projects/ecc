"""Bounded read-only flow ledger and step-result aggregation for workspace queries."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DEFAULT_MAX_FLOW_BYTES = 16 * 1024 * 1024
LedgerAvailability = Literal["available", "missing", "invalid", "oversized"]


@dataclass(frozen=True)
class FlowLedgerReadResult:
    availability: LedgerAvailability
    directory_exists: bool
    document: dict[str, Any] | None = None
    steps: tuple[dict[str, Any], ...] = ()
    raw_flow_status: str | None = None
    has_recoverable_ongoing: bool = False
    ongoing_run_id: str | None = None
    strict_valid: bool = False


def is_advisory_step(step: dict) -> bool:
    from chipcompiler.data import ADVISORY_FLOW_STEPS

    name = step.get("name")
    return isinstance(name, str) and name in ADVISORY_FLOW_STEPS


def effective_step_state(step: dict) -> str:
    raw = step.get("state")
    state = raw.lower() if isinstance(raw, str) else "unknown"
    if state == "skipped" or (state == "incomplete" and is_advisory_step(step)):
        return "success"
    return state


def compute_flow_run_status(flow_data: dict) -> str:
    """Aggregate even partial CLI evidence, ignoring non-record entries as discovery does."""
    steps = flow_data.get("steps")
    if not isinstance(steps, list):
        return "unstart"
    states = {effective_step_state(step) for step in steps if isinstance(step, dict)}
    if states & {"ongoing", "pending"}:
        return "ongoing"
    if states == {"success"}:
        return "success"
    if not states or states == {"unstart"}:
        return "unstart"
    if states == {"success", "unstart"}:
        return "partial"
    return "failed"


def _workspace_file(root: Path, directory: str, filename: str) -> Path | None:
    path = root / directory / filename
    if not path.exists() and not path.is_symlink():
        return None
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise OSError("invalid workspace file")
    return resolved


def _bounded_object(path: Path, max_bytes: int) -> dict | None:
    with path.open("rb") as stream:
        content = stream.read(max_bytes + 1)
    if len(content) > max_bytes:
        return None
    raw = json.loads(content.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    return raw


def _recoverable_ongoing(steps: list[dict]) -> tuple[bool, str | None]:
    """Mirror recover_interrupted_run(run_id=None, allow_markerless=True) after merging."""
    from chipcompiler.data import StateEnum

    recoverable = False
    for step in steps:
        if step.get("state") != StateEnum.Ongoing.value:
            continue
        info = step.get("info")
        execution = info.get("execution") if isinstance(info, dict) else None
        if not isinstance(execution, dict):
            # Both runtime_operation and markerless steps qualify without a run ID.
            recoverable = True
            continue
        run_id = execution.get("run_id")
        if execution.get("schema_version") == 1 and isinstance(run_id, str) and run_id:
            return True, run_id
    return recoverable, None


def _merge_step_results(root: Path, steps: list[dict], max_bytes: int) -> None:
    from chipcompiler.data.step.directories import recorded_step_directory
    from chipcompiler.data.step.results import SCHEMA_VERSION, STATE_FILE, replace_step_results

    for step in steps:
        try:
            path = _workspace_file(root, recorded_step_directory(step), STATE_FILE)
            if path is None or path.stat().st_size > max_bytes:
                continue
            stored = _bounded_object(path, max_bytes)
        except (OSError, ValueError):
            continue
        if (
            stored is not None
            and stored.get("schema_version") == SCHEMA_VERSION
            and stored.get("step") == step["name"]
            and stored.get("tool") == step["tool"]
        ):
            replace_step_results(step, stored)


def _ledger_steps(raw: dict, *, validate_records: bool, reject_duplicates: bool) -> list[dict]:
    from chipcompiler.data.flow.document import _validate_step_records

    steps = raw.get("steps")
    if not isinstance(steps, list):
        raise ValueError("expected a flow steps list")
    if validate_records:
        _validate_step_records(raw)
    elif any(
        not isinstance(s, dict)
        or any(not isinstance(s.get(k), str) or not s[k] for k in ("name", "tool", "state"))
        for s in steps
    ):
        raise ValueError("invalid flow step records")
    if reject_duplicates and len({(s["name"], s["tool"]) for s in steps}) != len(steps):
        raise ValueError("duplicate flow step identity")
    return steps


def read_workspace_flow_ledger(
    workspace_dir: str | Path,
    *,
    max_bytes: int = DEFAULT_MAX_FLOW_BYTES,
    validate_records: bool = True,
    reject_duplicate_identities: bool = False,
) -> FlowLedgerReadResult:
    """Read once, without loading, locking or repairing a workspace."""
    try:
        if not Path(workspace_dir).is_dir():
            return FlowLedgerReadResult("missing", directory_exists=False)
        root = Path(workspace_dir).resolve()
        path = _workspace_file(root, "home", "flow.json")
        if path is None:
            return FlowLedgerReadResult("missing", directory_exists=True)
        raw = _bounded_object(path, max_bytes)
        if raw is None:
            return FlowLedgerReadResult("oversized", directory_exists=True)
        from chipcompiler.data.flow import document
        from chipcompiler.data.schema_versions import FLOW_JSON, ensure_supported_schema_version
        from chipcompiler.data.step.results import results_digest

        ensure_supported_schema_version(FLOW_JSON, path, raw)
        steps = _ledger_steps(
            raw, validate_records=validate_records, reject_duplicates=reject_duplicate_identities
        )
        digest = raw.get(document.STEP_RESULTS_DIGEST_FIELD)
        if isinstance(digest, str) and digest == results_digest(steps):
            _merge_step_results(root, steps, max_bytes)
        recoverable, run_id = _recoverable_ongoing(steps)
        # The matrix can display unknown steps, but cannot authorize their recovery.
        try:
            if not validate_records:
                document._validate_step_records(raw)
            document._validate_step_states(raw)
            strict_valid = True
        except ValueError:
            if validate_records or any(
                not isinstance(s.get("state"), str) or not s["state"] for s in steps
            ):
                raise
            strict_valid = False
    except (OSError, ValueError):
        return FlowLedgerReadResult("invalid", directory_exists=True)
    return FlowLedgerReadResult(
        "available",
        directory_exists=True,
        document=raw,
        steps=tuple(steps),
        raw_flow_status=compute_flow_run_status(raw),
        has_recoverable_ongoing=recoverable,
        ongoing_run_id=run_id,
        strict_valid=strict_valid,
    )
