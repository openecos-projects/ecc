"""Fail-closed checklist evaluation for post-harden KLayout finishing and signoff steps.

A post-harden step writes these items into its own step checklist when it
finishes; the workspace checklist then picks them up like any other step's,
from this workspace or through signoff lineage. Missing summaries, missing or
empty ``.lyrdb``/``.lvsdb`` databases, invalid or non-zero violation/mismatch
counts, and zero extracted LVS devices fail closed with blocking items.
"""

from pathlib import Path
from typing import Final

from chipcompiler.data.checklist import ChecklistItem, CheckOwner, CheckPolicy, CheckState
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import POST_HARDEN_GDS_STEPS, SkippableStepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.store import PinnedStepSnapshot, pin_step_generation
from chipcompiler.utility import JsonReadError, json_read_strict
from chipcompiler.utility.path import resolve_relative_child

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
    if (
        candidate.is_absolute()
        or ".." in candidate.parts
        or not candidate.parts
        or "\\" in raw
        or "\x00" in raw
    ):
        return None
    path = step_dir
    for part in candidate.parts:
        path = path / part
        if path.is_symlink():
            return None
    return path


def stage_post_harden_evidence(step_dir: Path, step_name: str, staging: Path) -> None:
    """Commit the summary and exactly the report files that summary references."""
    from chipcompiler.storage.generation.verify import copy_file_to_staging_nofollow

    def stage(raw: object, folder: str, extension: str) -> Path:
        path = _resolve_report_path(step_dir, raw)
        if (
            path is None
            or path.parent != step_dir / folder
            or path.suffix != extension
            or not path.is_file()
            or not path.stat().st_size
        ):
            raise ValueError(f"Invalid {step_name} evidence path: {raw!r}")
        relative = path.relative_to(step_dir)
        copy_file_to_staging_nofollow(staging, relative.parts, path)
        return staging / relative

    summary = stage(f"feature/{step_name}.step.json", "feature", ".json")
    payload = json_read_strict(summary)
    if not isinstance(payload, dict):
        raise ValueError(f"Malformed {step_name} summary")
    if step_name in POST_HARDEN_CHECKER_SPECS:
        _, _, key, kind = POST_HARDEN_CHECKER_SPECS[step_name]
        stage(payload.get(key), "report", f".{kind}")
        if "report_summary" in payload:
            stage(payload["report_summary"], "report", ".rpt")
    else:
        gds = _resolve_report_path(staging, payload.get("output_gds"))
        if (
            gds is None
            or gds.parent != staging / "output"
            or not gds.is_file()
            or not gds.stat().st_size
        ):
            raise ValueError(f"Missing staged output GDS for {step_name}")


def _evidence_path(snapshot: PinnedStepSnapshot, step_dir: Path, raw: object) -> Path | None:
    if not isinstance(raw, str):
        return None
    root = step_dir
    if snapshot.head is not None:
        root = step_dir / ".generations" / snapshot.head.active_generation_id
    path = _resolve_report_path(root, raw)
    if path is None:
        return None
    return snapshot.resolve(path.relative_to(root).as_posix(), required=False)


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


def _count(value: object) -> int | None:
    """A non-negative integer count from a step summary; None when invalid."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _evaluate_checker_step(
    workspace: Workspace,
    step_name: str,
    summary_rel: str,
    payload: dict | None,
    report_path: Path | None,
    error: str | None,
) -> list[dict]:
    gate_id, title, _, artifact_kind = POST_HARDEN_CHECKER_SPECS[step_name]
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

    report_exists = bool(
        report_path is not None and report_path.is_file() and report_path.stat().st_size > 0
    )
    report_rel = _rel_path(workspace, report_path) if report_path is not None else ""

    if step_name == SkippableStepEnum.GDS_LVS.value:
        matched = payload.get("matched") is True
        layout_devices = _count(payload.get("layout_devices"))
        layout_subcircuits = _count(payload.get("layout_subcircuits"))
        # Every count is required: a missing key is an invalid summary, never 0.
        mismatches = [
            _count(payload.get(key))
            for key in (
                "net_mismatches",
                "device_mismatches",
                "pin_mismatches",
                "subcircuit_mismatches",
            )
        ]
        circuits = payload.get("mismatched_circuits")
        circuit_count = len(circuits) if isinstance(circuits, list) else None
        total_mismatches = (
            sum(count for count in mismatches if count is not None)
            if None not in mismatches and circuit_count is not None
            else None
        )
        if not report_exists:
            gate_state = CheckState.FAILED
            gate_summary = "GDS LVS database is missing or empty."
        elif layout_devices is None or layout_subcircuits is None or total_mismatches is None:
            gate_state = CheckState.FAILED
            gate_summary = "GDS LVS summary has a missing or invalid device or mismatch count."
        elif layout_devices == 0 and layout_subcircuits == 0:
            # Black-boxed cells hold no devices, but their instances are compared.
            gate_state = CheckState.FAILED
            gate_summary = (
                "GDS LVS compared 0 layout devices and 0 subcircuit instances "
                "(fail-closed vacuous check)."
            )
        elif matched and total_mismatches == 0 and circuit_count == 0:
            gate_state = CheckState.PASS
            gate_summary = (
                f"GDS LVS matched in {payload.get('mode')} mode "
                f"({layout_devices} layout devices, {layout_subcircuits} subcircuit "
                "instances, 0 mismatches)."
            )
        else:
            gate_state = CheckState.FAILED
            gate_summary = (
                f"GDS LVS mismatch: status={payload.get('status', 'unknown')}, "
                f"mismatches={total_mismatches}, circuits={circuit_count}."
            )
    else:
        violations = _count(payload.get("total_violations"))
        clean = payload.get("clean")
        if not report_exists:
            gate_state = CheckState.FAILED
            gate_summary = f"{step_name} {artifact_kind} database is missing or empty."
        elif violations is None:
            gate_state = CheckState.FAILED
            gate_summary = (
                f"{step_name} reported an invalid violation count: "
                f"{payload.get('total_violations')!r}."
            )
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


def _evaluate_gds_step(
    workspace: Workspace,
    step_name: str,
    summary_rel: str,
    gds_path: Path | None,
    error: str | None,
) -> list[dict]:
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
    name = step.name
    checker = POST_HARDEN_CHECKER_SPECS.get(name)
    if checker is None and name not in POST_HARDEN_GDS_STEPS:
        return []
    summary = f"feature/{name}.step.json"
    summary_rel = _rel_path(workspace, step_dir / summary)
    try:
        with pin_step_generation(step_dir, name) as snapshot:
            entry = workspace.flow.get_step(name) or {}
            if snapshot.head is None:
                if (
                    (step_dir / ".generations").exists()
                    or "active_generation_id" in entry
                    or "manifest_sha256" in entry
                ):
                    raise ValueError("Missing committed signoff generation")
            elif (
                entry.get("active_generation_id", snapshot.head.active_generation_id)
                != snapshot.head.active_generation_id
                or entry.get("manifest_sha256", snapshot.head.manifest_sha256)
                != snapshot.head.manifest_sha256
            ):
                raise ValueError("Signoff generation differs from the accepted ledger entry")
            path = _evidence_path(snapshot, step_dir, summary)
            if path is None:
                raise ValueError(f"Missing post-harden summary: {name}.step.json")
            summary_rel = _rel_path(workspace, path)
            payload, error = _load_step_summary(path)
            key = checker[2] if checker else "output_gds"
            artifact = _evidence_path(snapshot, step_dir, (payload or {}).get(key))
            if checker:
                if payload is not None and "report_summary" in payload:
                    report = _evidence_path(snapshot, step_dir, payload["report_summary"])
                    if (
                        report is None
                        or report.parent != path.parent.parent / "report"
                        or report.suffix != ".rpt"
                        or not report.is_file()
                        or not report.stat().st_size
                    ):
                        raise ValueError("Invalid signoff summary report")
                if artifact is not None and (
                    artifact.suffix != f".{checker[3]}"
                    or artifact.parent != path.parent.parent / "report"
                ):
                    artifact = None
                return _evaluate_checker_step(
                    workspace, name, summary_rel, payload, artifact, error
                )
            if payload is not None and key not in payload and snapshot.head is None:
                design = workspace.design.name
                for file in (f"{design}_{name}.gds", f"{design}.gds"):
                    candidate = _evidence_path(snapshot, step_dir, f"output/{file}")
                    if candidate is not None and candidate.is_file():
                        artifact = candidate
                        break
            if artifact is not None and (
                artifact.parent != path.parent.parent / "output" or artifact.suffix != ".gds"
            ):
                artifact = None
            return _evaluate_gds_step(workspace, name, summary_rel, artifact, error)
    except (OSError, WorkspaceError, ValueError) as exc:
        if checker:
            return _evaluate_checker_step(workspace, name, summary_rel, None, None, str(exc))
        return _evaluate_gds_step(workspace, name, summary_rel, None, str(exc))
