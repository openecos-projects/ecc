from pathlib import Path

from chipcompiler.analysis.qor.models import SCHEMA_VERSION
from chipcompiler.analysis.qor.schema import validate_report
from chipcompiler.cli.inspection.evidence_summary import qor_score
from chipcompiler.cli.inspection.project_artifacts import read_workspace_artifact
from chipcompiler.engine.snapshot.limits import ENGINEERING_SNAPSHOT_MAX_BYTES
from chipcompiler.project.workspace_state import FlowLedgerReadResult, read_workspace_flow_ledger


def read_workspace_flow_with_ledger(root: Path) -> tuple[list[dict], str, FlowLedgerReadResult]:
    # The matrix resolves step policy itself, including unknown-step diagnostics.
    ledger = read_workspace_flow_ledger(
        root,
        max_bytes=ENGINEERING_SNAPSHOT_MAX_BYTES,
        validate_records=False,
        reject_duplicate_identities=True,
    )
    return list(ledger.steps), ledger.raw_flow_status or ledger.availability, ledger


def read_workspace_flow(root: Path) -> tuple[list[dict], str]:
    steps, flow_status, _ = read_workspace_flow_with_ledger(root)
    return steps, flow_status


def read_workspace_qor(
    root: Path,
    *,
    flow: tuple[list[dict], str] | None = None,
    allow_legacy: bool = False,
) -> dict:
    """Assess saved QoR against the current workspace and its flow ledger."""
    steps, flow_status = flow if flow is not None else read_workspace_flow(root)
    source = root / "home" / "qor_report.json"
    result = read_workspace_artifact(root, source, ENGINEERING_SNAPSHOT_MAX_BYTES)
    record = {
        "score": None,
        "availability": result.status,
        "scalar_status": None,
        "profile": None,
        "scoring_engine": None,
        "source": str(source),
        "provisional": flow_status == "ongoing",
    }
    if result.status != "available" or result.data is None:
        return record
    report = result.data
    if allow_legacy and not (
        report.get("schema_version") == SCHEMA_VERSION
        or "scoring_engine" in report
        or "flow_steps" in report
    ):
        score = qor_score(report)
        record["availability"] = "not_rated" if score is None else "available"
        record["score"] = score
        return record
    try:
        invalid = bool(validate_report(report))
    except (TypeError, ValueError, OverflowError):
        invalid = True
    if invalid:
        record["availability"] = "invalid"
        return record
    summary = report["scalar_summary"]
    try:
        identity_matches = Path(report["workspace"]).resolve() == root.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        identity_matches = False
    if not identity_matches:
        record["availability"] = "identity_mismatch"
        return record
    record.update(
        scalar_status=summary["status"],
        profile=summary["profile"],
        scoring_engine=report["scoring_engine"],
    )
    states = {step["name"]: step["state"] for step in steps}
    if (
        flow_status in {"missing", "invalid", "oversized"}
        or len(states) != len(steps)
        or report["flow_steps"] != states
    ):
        record["availability"] = "stale"
    elif summary["score"] is None or summary["status"] == "NOT_RATED":
        record["availability"] = "not_rated"
    else:
        record["score"] = summary["score"]
    return record
