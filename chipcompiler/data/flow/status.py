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
    from chipcompiler.data.types import ADVISORY_FLOW_STEPS

    name = step.get("name")
    return isinstance(name, str) and name in ADVISORY_FLOW_STEPS


def effective_step_state(step: dict) -> str:
    raw = step.get("state")
    state = raw.lower() if isinstance(raw, str) else "unknown"
    if state == "skipped" or (state == "incomplete" and is_advisory_step(step)):
        return "success"
    return state


def get_run_status(flow_data: dict) -> str:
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
