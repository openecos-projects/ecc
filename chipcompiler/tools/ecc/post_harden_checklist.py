"""Fail-closed checklist evaluation for post-harden KLayout finishing and signoff steps.

Post-harden steps are optional and skipped by default. When a post-harden step is
disabled or absent from ``home/flow.json``, it emits no checklist items (matching
``post_route_lec``). When enabled, missing summaries, missing/empty ``.lyrdb`` or
``.lvsdb`` databases, non-zero violation/mismatch counts, or zero extracted LVS
devices fail closed with blocking checklist items.
"""

from pathlib import Path
from typing import Final

from chipcompiler.data import (
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    SkippableStepEnum,
    StateEnum,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data.step import StepDirectories
from chipcompiler.utility import JsonReadError, json_read_strict

#: (gate_id, title, report_payload_key, artifact_kind) per post-harden checker step.
POST_HARDEN_CHECKER_SPECS: Final[dict[str, tuple[str, str, str, str]]] = {
    SkippableStepEnum.GDS_DRC.value: (
        "qor.gds_drc.clean",
        "Full-mask GDS DRC clean",
        "report_lyrdb",
        "lyrdb",
    ),
    SkippableStepEnum.GDS_ANTENNA.value: (
        "qor.gds_antenna.clean",
        "GDS antenna check clean",
        "report_lyrdb",
        "lyrdb",
    ),
    SkippableStepEnum.DENSITY_CHECK.value: (
        "qor.density.clean",
        "Metal/FEOL density check clean",
        "report_lyrdb",
        "lyrdb",
    ),
    SkippableStepEnum.GDS_LVS.value: (
        "qor.gds_lvs.clean",
        "Transistor-level GDS LVS clean",
        "report_lvsdb",
        "lvsdb",
    ),
}

POST_HARDEN_GDS_STEPS: Final[frozenset[str]] = frozenset(
    {
        SkippableStepEnum.CHIP_FINISH.value,
        SkippableStepEnum.DUMMY_FILL.value,
    }
)

POST_HARDEN_STEPS: Final[frozenset[str]] = frozenset(
    (*POST_HARDEN_GDS_STEPS, *POST_HARDEN_CHECKER_SPECS)
)


def _rel_path(workspace: Workspace, path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.resolve().relative_to(Path(workspace.directory).resolve()).as_posix()
    except ValueError:
        return str(path)


def _record(
    *,
    item_id: str,
    step: str,
    category: str,
    owner: CheckOwner,
    state: CheckState,
    title: str,
    summary: str,
    path_text: str,
) -> dict:
    return ChecklistItem(
        id=item_id,
        step=step,
        category=category,
        owner=owner,
        policy=CheckPolicy.BLOCK,
        state=state,
        title=title,
        summary=summary,
        source={"kind": category, "path": path_text},
        evidence=[{"kind": category, "path": path_text}] if path_text else [],
    ).to_record()


def _resolve_report_path(step_dir: Path, raw: object) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else step_dir / candidate


def _load_step_summary(summary_path: Path) -> tuple[dict | None, str | None]:
    if not summary_path.is_file():
        return None, f"Missing post-harden summary: {summary_path.name}"
    try:
        payload = json_read_strict(summary_path)
    except (OSError, JsonReadError) as exc:
        return None, f"Malformed post-harden summary {summary_path.name}: {exc}"
    if not isinstance(payload, dict):
        return None, f"Post-harden summary {summary_path.name} is not a JSON object"
    return payload, None


def _evaluate_checker_step(workspace: Workspace, step_name: str, step_dir: Path) -> list[dict]:
    gate_id, title, report_key, artifact_kind = POST_HARDEN_CHECKER_SPECS[step_name]
    summary_path = step_dir / "feature" / f"{step_name}.step.json"
    summary_rel = _rel_path(workspace, summary_path)
    payload, error = _load_step_summary(summary_path)

    if error is not None or payload is None:
        return [
            _record(
                item_id=gate_id,
                step=step_name,
                category="qor_gate",
                owner=CheckOwner.QOR,
                state=CheckState.FAILED,
                title=title,
                summary=error or "Missing post-harden summary.",
                path_text=summary_rel,
            ),
            _record(
                item_id=f"artifact.{step_name}.{artifact_kind}",
                step=step_name,
                category="artifact",
                owner=CheckOwner.CHECKLIST,
                state=CheckState.UNAVAILABLE,
                title=f"{step_name} {artifact_kind} database",
                summary=f"Required {artifact_kind} database could not be verified.",
                path_text=summary_rel,
            ),
        ]

    report_path = _resolve_report_path(step_dir, payload.get(report_key))
    report_exists = bool(
        report_path is not None and report_path.is_file() and report_path.stat().st_size > 0
    )
    report_rel = _rel_path(workspace, report_path) if report_path is not None else ""

    if step_name == SkippableStepEnum.GDS_LVS.value:
        matched = payload.get("matched") is True
        layout_devices = payload.get("layout_devices")
        net_mismatches = payload.get("net_mismatches", 0)
        device_mismatches = payload.get("device_mismatches", 0)
        pin_mismatches = payload.get("pin_mismatches", 0)
        mismatched_circuits = payload.get("mismatched_circuits") or []
        valid_counts = (
            isinstance(layout_devices, int)
            and not isinstance(layout_devices, bool)
            and isinstance(net_mismatches, int)
            and isinstance(device_mismatches, int)
            and isinstance(pin_mismatches, int)
        )
        total_mismatches = (
            (net_mismatches + device_mismatches + pin_mismatches) if valid_counts else -1
        )
        if not report_exists:
            gate_state = CheckState.FAILED
            gate_summary = "GDS LVS database is missing or empty."
        elif not isinstance(layout_devices, int) or not valid_counts or layout_devices <= 0:
            gate_state = CheckState.FAILED
            gate_summary = "GDS LVS extracted 0 layout devices (fail-closed vacuous check)."
        elif matched and total_mismatches == 0 and not mismatched_circuits:
            gate_state = CheckState.PASS
            gate_summary = f"GDS LVS matched ({layout_devices} layout devices, 0 mismatches)."
        else:
            gate_state = CheckState.FAILED
            gate_summary = (
                f"GDS LVS mismatch: status={payload.get('status', 'unknown')}, "
                f"mismatches={total_mismatches}, circuits={len(mismatched_circuits)}."
            )
    else:
        violations = payload.get("total_violations")
        clean = payload.get("clean")
        if not report_exists:
            gate_state = CheckState.FAILED
            gate_summary = f"{step_name} {artifact_kind} database is missing or empty."
        elif not isinstance(violations, int) or isinstance(violations, bool) or violations < 0:
            gate_state = CheckState.FAILED
            gate_summary = f"{step_name} reported an invalid violation count: {violations!r}."
        elif violations == 0 and clean is True:
            gate_state = CheckState.PASS
            gate_summary = f"{title}: 0 violations."
        else:
            gate_state = CheckState.FAILED
            gate_summary = f"{title} failed with {violations} violation(s)."

    artifact_state = CheckState.PASS if report_exists else CheckState.UNAVAILABLE
    artifact_summary = (
        f"Verified non-empty {artifact_kind} database."
        if report_exists
        else f"Missing or empty {artifact_kind} database."
    )
    return [
        _record(
            item_id=gate_id,
            step=step_name,
            category="qor_gate",
            owner=CheckOwner.QOR,
            state=gate_state,
            title=title,
            summary=gate_summary,
            path_text=summary_rel,
        ),
        _record(
            item_id=f"artifact.{step_name}.{artifact_kind}",
            step=step_name,
            category="artifact",
            owner=CheckOwner.CHECKLIST,
            state=artifact_state,
            title=f"{step_name} {artifact_kind} database",
            summary=artifact_summary,
            path_text=report_rel or summary_rel,
        ),
    ]


def _evaluate_gds_step(workspace: Workspace, step_name: str, step_dir: Path) -> list[dict]:
    summary_path = step_dir / "feature" / f"{step_name}.step.json"
    summary_rel = _rel_path(workspace, summary_path)
    payload, error = _load_step_summary(summary_path)
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    gds_path: Path | None = None
    if payload is not None:
        gds_path = _resolve_report_path(step_dir, payload.get("output_gds"))
    if gds_path is None and design:
        for candidate in (
            step_dir / "output" / f"{design}_{step_name}.gds",
            step_dir / "output" / f"{design}.gds",
        ):
            if candidate.is_file():
                gds_path = candidate
                break
    gds_ok = bool(gds_path is not None and gds_path.is_file() and gds_path.stat().st_size > 0)
    ok = error is None and gds_ok
    return [
        _record(
            item_id=f"artifact.{step_name}.gds",
            step=step_name,
            category="artifact",
            owner=CheckOwner.CHECKLIST,
            state=CheckState.PASS if ok else CheckState.UNAVAILABLE,
            title=f"{step_name} output GDS",
            summary=(
                "Verified non-empty output GDS and step summary."
                if ok
                else (error or f"Missing or empty output GDS for {step_name}.")
            ),
            path_text=_rel_path(workspace, gds_path) if gds_path is not None else summary_rel,
        )
    ]


def post_harden_step_checklist_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    """Build checklist items for one post-harden KLayout step."""
    step_dir = (
        Path(step.directory) if step.directory else StepDirectories.of(workspace).path(step.name)
    )
    if step.name in POST_HARDEN_CHECKER_SPECS:
        return _evaluate_checker_step(workspace, step.name, step_dir)
    if step.name in POST_HARDEN_GDS_STEPS:
        return _evaluate_gds_step(workspace, step.name, step_dir)
    return []


def post_harden_workspace_checklist_items(workspace: Workspace) -> list[dict]:
    """Build aggregate checklist items for all enabled post-harden steps in ``home/flow.json``."""
    flow = getattr(workspace, "flow", None)
    if flow is None:
        return []
    directories = StepDirectories.of(workspace)
    items: list[dict] = []
    for record in flow.steps():
        step_name = str(record.get("name") or "")
        if step_name not in POST_HARDEN_STEPS:
            continue
        if str(record.get("state") or "") == StateEnum.Skipped.value:
            continue
        step_dir = directories.path(step_name)
        if step_name in POST_HARDEN_CHECKER_SPECS:
            items.extend(_evaluate_checker_step(workspace, step_name, step_dir))
        else:
            items.extend(_evaluate_gds_step(workspace, step_name, step_dir))
    return items
