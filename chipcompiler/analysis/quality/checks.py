"""Reconcile independent gate receipts before suppressing dependent missing outputs."""

from chipcompiler.analysis.qor.gate_catalog import WORKSPACE_GATES
from chipcompiler.data.checklist import (
    CHECKLIST_SCHEMA_VERSION,
    CheckState,
    summarize_checklist_records,
)

from .measurements import Measurements
from .reader import Workspace, identifier, mapping, records, step_identifier

_STATES = {state.value for state in CheckState}
_SPECS = {gate.id: gate for gate in WORKSPACE_GATES}
_Checks = dict[tuple[str, str], dict]


def _status(value: object) -> str | None:
    """The canonical checklist uses ready. Earlier reports also used passed."""
    if value == "passed":
        return "ready"
    return value if isinstance(value, str) and value in ("ready", "blocked", "attention") else None


def _valid_gate(item: dict) -> bool:
    state = item.get("state")
    return isinstance(state, str) and state in _STATES and type(item.get("blocked")) is bool


def _items(ws: Workspace, checklist: dict, *, frozen: bool) -> tuple[list[dict], bool]:
    """Compare complete records only. Keep readable blockers from incomplete sets."""
    source = "snapshot.checklist" if frozen else "home/checklist.json"
    raw = checklist.get("items" if frozen else "checklist")
    items = records(raw)
    complete = (
        isinstance(raw, list)
        and bool(items)
        and len(items) == len(raw)
        and all(
            identifier(item.get("id")) and step_identifier(item.get("step")) and _valid_gate(item)
            for item in items
        )
    )
    if not complete or (not frozen and checklist.get("schema_version") != CHECKLIST_SCHEMA_VERSION):
        ws.issue("invalid_checklist", source)
        return items, False

    summary, status = summarize_checklist_records(items)
    saved = _status(checklist.get("status"))
    # The snapshot projection can omit the legacy passed token.
    if saved is None and not (frozen and "status" not in checklist):
        ws.issue("invalid_checklist", source)
    elif saved is not None and saved != status:
        ws.issue("checklist_conflict", source)

    if "summary" in checklist:
        counts = mapping(checklist["summary"])
        if counts.keys() != summary.keys() or any(
            type(value) is not int or value < 0 for value in counts.values()
        ):
            ws.issue("invalid_checklist", source)
        elif counts != summary:
            ws.issue("checklist_conflict", source)
    return items, True


def _combine(ws: Workspace, original: dict, other: dict) -> dict:
    if not original:
        return other
    if any(original.get(key) != other.get(key) for key in ("state", "blocked")):
        if _valid_gate(original) and _valid_gate(other):
            ws.issue("gate_conflict", original["id"], original["step"])
        if other.get("blocked") is True or (
            original.get("blocked") is not True and original.get("state") == "pass"
        ):
            return {**original, **other}
    return original


def _reconciled(ws: Workspace) -> _Checks:
    rows: _Checks = {}
    items, complete = _items(ws, ws.checklist, frozen=False)
    for row in items:
        name, key = row.get("step"), row.get("id")
        if not step_identifier(name) or not identifier(key):
            continue
        source = mapping(row.get("source"))
        if source.get("workspace_id") not in (None, ws.workspace_id) and not source.get(
            "inherited"
        ):
            ws.issue("gate_conflict", key, name)
        if _valid_gate(row) and row.get("policy") in ("warn", "block"):
            expected = row["policy"] == "block" and row.get("state") in ("failed", "unavailable")
            if row.get("blocked") is not expected:
                ws.issue("gate_conflict", key, name)
        rows[name, key] = _combine(ws, rows.get((name, key), {}), row)

    frozen = mapping(ws.snapshot.get("checklist")) if ws.snapshot_current else {}
    if frozen:
        expected_keys = set(rows)
        matched = set()
        snapshot_items, snapshot_complete = _items(ws, frozen, frozen=True)
        for item in snapshot_items:
            name, key = item.get("step"), item.get("id")
            if not step_identifier(name) or not identifier(key):
                continue
            matched.add((name, key))
            rows[name, key] = _combine(ws, rows.get((name, key), {}), item)
        live_status = _status(ws.checklist.get("status"))
        frozen_status = _status(frozen.get("status"))
        if (complete and snapshot_complete and matched != expected_keys) or (
            live_status and frozen_status and live_status != frozen_status
        ):
            ws.issue("checklist_conflict", "snapshot.checklist")
    return rows


def _workspace_gates(ws: Workspace, present: set[str], result: _Checks) -> None:
    """Use an explicit workspace failure as a cross-check, never as a second score."""
    live = mapping(ws.qor.get("feasibility"))
    stored = mapping(mapping(ws.snapshot.get("qorSnapshotExtension")).get("feasibility"))
    if not ws.snapshot_current:
        stored = {}
    if live and stored and live.get("status") != stored.get("status"):
        ws.issue("gate_conflict", "qor.feasibility")
    for source in (live, stored):
        for item in records(source.get("gates")):
            key = item.get("id")
            if not identifier(key) or item.get("state") != "failed":
                continue
            spec = _SPECS.get(key)
            if spec is None or spec.step not in present:
                continue
            blocked = item.get("blocks_tapeout", item.get("blocksTapeout", spec.blocks_tapeout))
            aliases = spec.qor_gate_ids or (key,)
            gate = next((alias for alias in aliases if (spec.step, alias) in result), aliases[0])
            existing = result.get((spec.step, gate))
            if existing:
                if existing.get("state") in ("failed", "warning") and (
                    existing.get("blocked") or not blocked
                ):
                    continue
                ws.issue("gate_conflict", gate, spec.step)
            result[spec.step, gate] = {
                "step": spec.step,
                "id": key,
                "state": "failed",
                "policy": "block" if blocked else "warn",
                "blocked": bool(blocked),
                "origin": "home/qor_report.json",
            }


def scoped_checks(ws: Workspace, plan: dict, data: Measurements) -> _Checks:
    """Filter only absent scheduled work and its downstream artifacts.

    A recorded independent quality failure (including an inherited one) remains
    visible even if its step lies outside a partial execution request.
    """
    present = {step["name"] for step in ws.steps if step.get("state") == "Success"}
    planned = set(plan["requestedSteps"])
    if plan["endStep"]:
        for step in ws.steps:
            planned.add(step["name"])
            if step["name"] == plan["endStep"]:
                break
    present &= planned
    result: _Checks = {}
    for (name, key), item in _reconciled(ws).items():
        source = mapping(item.get("source"))
        independent = item.get("state") == "failed" and (
            item.get("category") in ("quality", "quality_gate", "configuration", "provenance")
            or source.get("inherited") is True
        )
        if not independent and (name not in present | {"workspace"} or name in data.invalid_steps):
            continue
        gate_id = source.get("gate_id")
        if identifier(gate_id):
            key = gate_id
        result[name, key] = _combine(ws, result.get((name, key), {}), item)
    _workspace_gates(ws, present, result)
    for pair in data.gates:
        if pair[0] in present:
            result.setdefault(pair, {})
    return result
