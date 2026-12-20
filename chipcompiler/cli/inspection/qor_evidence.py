"""Share the bounded artifact reader and its limits with legacy callers."""

from chipcompiler.analysis.diagnostics.qor import read_workspace_qor as read_workspace_qor
from chipcompiler.data.artifacts.read import ENGINEERING_SNAPSHOT_MAX_BYTES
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
