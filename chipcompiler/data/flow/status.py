"""Read-only status projection of the committed flow."""

import os
from pathlib import Path

CORRUPT_FLOW_JSON = "CORRUPT"


def flow_step_status(state: str) -> str:
    """The CLI status of a flow step run state, e.g. ``Success`` -> ``success``."""
    return state.lower()


def read_flow_json(run_dir: str) -> dict | str | None:
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.schema_versions import UnsupportedSchemaVersionError

    path = os.path.join(run_dir, "home", "flow.json")
    if not os.path.isfile(path):
        return None
    try:
        return dict(load_flow_document(Path(path)))
    except (UnsupportedSchemaVersionError, ValueError, OSError):
        return CORRUPT_FLOW_JSON


def _safe_steps(flow_data: dict) -> list[dict]:
    steps = flow_data.get("steps", [])
    if not isinstance(steps, list):
        return []
    return [s for s in steps if isinstance(s, dict)]


def is_advisory_step(step: dict) -> bool:
    """Whether *step* names an advisory flow step (guarded against non-string names)."""
    from chipcompiler.data.types import ADVISORY_FLOW_STEPS

    name = step.get("name")
    return isinstance(name, str) and name in ADVISORY_FLOW_STEPS


def get_run_status(flow_data: dict) -> str:
    steps = _safe_steps(flow_data)
    if not steps:
        return "unstart"
    states = set()
    for step in steps:
        raw_state = step.get("state", "")
        state = flow_step_status(raw_state) if isinstance(raw_state, str) else "unknown"
        if state == "skipped":
            state = "success"
        if is_advisory_step(step) and state == "incomplete":
            state = "success"
        states.add(state)
    if states & {"ongoing", "pending"}:
        return "ongoing"
    if states & {"incomplete", "invalid"}:
        return "failed"
    if states == {"success"}:
        return "success"
    if states == {"unstart"}:
        return "unstart"
    if states <= {"success", "unstart"}:
        # A bounded rerun (--only / --from / --to) leaves the executed
        # prefix success and the stale suffix unstart until the user
        # re-runs it: that is partial progress, not a failure.
        return "partial"
    return "failed"
