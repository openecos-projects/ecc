"""Project workspace registration checks and explicit repair.

The CLI owns execution state in workspace files and no longer synchronizes
cached range, status, or parameter fields in project.json. Doctor checks
directory existence, workspace readability, and unregistered directories.
Repair removes missing-directory entries and registers existing workspaces;
unreadable workspace files must be restored without deleting their registration.

Keep module-level imports cheap: this module sits on the CLI startup path.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.project.manifest import ManifestError, ProjectManifest
from chipcompiler.project.manifest_write import now_iso, update_manifest
from chipcompiler.project.retention import is_intentionally_unregistered

INVALID_WORKSPACE = "invalid-workspace"
MISSING_DIRECTORY = "missing-directory"
UNREGISTERED_DIRECTORY = "unregistered-directory"
REFRESH_STAGING = "refresh-staging"


@dataclass(frozen=True)
class ConsistencyFinding:
    check: str
    workspace_id: str
    workspace_path: str
    detail: str


@dataclass(frozen=True)
class FixAction:
    finding: ConsistencyFinding
    action: str  # removed | registered | existing | unchanged | failed
    detail: str = ""


def find_inconsistencies(manifest: ProjectManifest) -> list[ConsistencyFinding]:
    """All manifest ↔ directory inconsistencies, in a stable order.

    Entry checks follow manifest order; unregistered directories follow
    sorted directory names.
    """
    directory_findings = _scan_refresh_staging(manifest)
    staging_owners = {finding.workspace_id for finding in directory_findings}
    findings = []
    for entry in manifest.workspaces:
        finding = _check_entry(manifest, entry)
        if finding is not None and not (
            finding.check == MISSING_DIRECTORY and entry.workspace_id in staging_owners
        ):
            findings.append(finding)
    findings.extend(directory_findings)
    findings.extend(_scan_unregistered(manifest, {f.workspace_path for f in directory_findings}))
    return findings


def repair_findings(
    manifest: ProjectManifest, findings: list[ConsistencyFinding]
) -> list[FixAction]:
    """Repair every finding explicitly, one audited action per finding."""
    actions = []
    for finding in findings:
        if finding.check == UNREGISTERED_DIRECTORY:
            actions.append(_register_directory(manifest, finding))
        elif finding.check == MISSING_DIRECTORY:
            actions.append(_remove_dead_entry(manifest, finding))
        elif finding.check == REFRESH_STAGING:
            actions.append(
                FixAction(finding, "failed", "run ecc project reconcile before retrying")
            )
        else:
            actions.append(
                FixAction(finding, "failed", "restore the workspace files before retrying")
            )
    return actions


def _check_entry(manifest: ProjectManifest, entry) -> ConsistencyFinding | None:
    from chipcompiler.cli.project.workspace_registration import (
        WorkspaceRegistrationError,
        inspect_existing_workspace,
    )
    from chipcompiler.project.runtime_processes import identity_is_live

    path = entry.workspace_path
    if not os.path.isdir(path):
        return ConsistencyFinding(
            MISSING_DIRECTORY,
            entry.workspace_id,
            path,
            "workspace directory does not exist",
        )
    if entry.status == "archived":
        return None
    runtime_entry = (manifest.raw.get("runtime_processes") or {}).get(entry.workspace_id)
    if isinstance(runtime_entry, dict):
        try:
            if identity_is_live(runtime_entry):
                # Live processes can be replacing workspace files during inspection.
                return None
        except Exception:
            # Invalid or stale registrations must be inspected like any other workspace.
            pass
    try:
        inspect_existing_workspace(
            path,
            expected_design=manifest.design_name,
            expected_pdk=str(manifest.base_design.get("pdk") or ""),
        )
    except (WorkspaceRegistrationError, ManifestError) as exc:
        return ConsistencyFinding(
            INVALID_WORKSPACE,
            entry.workspace_id,
            path,
            f"workspace facts unreadable: {exc}",
        )
    return None


def _scan_refresh_staging(manifest: ProjectManifest) -> list[ConsistencyFinding]:
    from chipcompiler.engine.workspace.backup import refresh_staging_siblings

    findings = []
    siblings: dict[Path, list[Path] | OSError] = {}
    for entry in manifest.workspaces:
        target = Path(entry.workspace_path)
        parent = target.parent
        if parent not in siblings:
            try:
                siblings[parent] = sorted(parent.iterdir())
            except (FileNotFoundError, NotADirectoryError):
                siblings[parent] = []
            except OSError as exc:
                siblings[parent] = exc
        candidates = siblings[parent]
        if isinstance(candidates, OSError):
            findings.append(
                ConsistencyFinding(
                    INVALID_WORKSPACE,
                    entry.workspace_id,
                    str(target),
                    f"workspace parent unreadable: {candidates}",
                )
            )
            continue
        findings.extend(
            ConsistencyFinding(
                REFRESH_STAGING,
                entry.workspace_id,
                str(candidate),
                "interrupted workspace refresh requires reconciliation",
            )
            for candidate in refresh_staging_siblings(target, candidates)
        )
    return findings


def _scan_unregistered(
    manifest: ProjectManifest, staging_paths: set[str]
) -> list[ConsistencyFinding]:
    from chipcompiler.cli.project.workspace_registration import is_ecc_workspace_directory

    project_dir = manifest.project_dir
    registered = {os.path.realpath(w.workspace_path) for w in manifest.workspaces}
    findings = []
    for name in sorted(os.listdir(project_dir)):
        if name == "runs":
            # The legacy runs/ container holds run directories, never one workspace.
            continue
        path = os.path.join(project_dir, name)
        if path in staging_paths or os.path.realpath(path) in registered:
            continue
        if is_ecc_workspace_directory(path) and not is_intentionally_unregistered(
            manifest.raw, Path(path).resolve()
        ):
            findings.append(
                ConsistencyFinding(
                    UNREGISTERED_DIRECTORY,
                    name,
                    path,
                    "workspace directory has no manifest entry",
                )
            )
    return findings


def _remove_dead_entry(manifest: ProjectManifest, finding: ConsistencyFinding) -> FixAction:
    from chipcompiler.engine.workspace.backup import refresh_staging_siblings
    from chipcompiler.utility.workspace_lock import workspace_lock

    workspace_id = finding.workspace_id
    target = Path(finding.workspace_path)
    removed = False

    def mutate(document: dict) -> None:
        nonlocal removed
        entries = [e for e in document.get("workspaces", []) if isinstance(e, dict)]
        current = next(
            (entry for entry in entries if entry.get("workspace_id") == workspace_id), None
        )
        if current is None:
            return
        declared_path = current.get("workspace_path")
        if (
            not isinstance(declared_path, str)
            or (Path(manifest.project_dir) / declared_path).resolve() != target
        ):
            return
        removed = True
        # Mirrors the delete-workspace mutation: drop the entry and null
        # every reference (lineage, baseline, best) that pointed at it.
        document["workspaces"] = [e for e in entries if e.get("workspace_id") != workspace_id]
        for entry in document["workspaces"]:
            if entry.get("source_workspace_id") == workspace_id:
                entry["source_workspace_id"] = None
        for field in ("qor_baseline", "best_workspace"):
            selection = document.get(field)
            if isinstance(selection, dict) and selection.get("workspace_id") == workspace_id:
                document[field] = None
        document["updated_at"] = now_iso()

    def remove() -> FixAction:
        if target.is_dir():
            return FixAction(finding, "unchanged", "workspace directory is present")
        try:
            if refresh_staging_siblings(target):
                return FixAction(finding, "failed", "run ecc project reconcile before retrying")
        except (FileNotFoundError, NotADirectoryError):
            pass
        if not update_manifest(manifest.project_dir, mutate):
            return FixAction(finding, "failed", "manifest update failed")
        return FixAction(finding, "removed" if removed else "unchanged")

    try:
        if target.parent.is_dir():
            with workspace_lock(target, blocking=False):
                return remove()
        return remove()
    except OSError as exc:
        return FixAction(finding, "failed", str(exc))


def _register_directory(manifest: ProjectManifest, finding: ConsistencyFinding) -> FixAction:
    from chipcompiler.cli.project.workspace_registration import (
        WorkspaceRegistrationError,
        import_managed_workspace,
    )

    base_design = manifest.base_design
    try:
        outcome, _metadata = import_managed_workspace(
            manifest.project_dir,
            design_name=manifest.design_name,
            workspace_id=finding.workspace_id,
            workspace_path=finding.workspace_path,
            expected_pdk=str(base_design.get("pdk") or ""),
            automatic=True,
        )
    except WorkspaceRegistrationError as exc:
        return FixAction(finding, "failed", str(exc))
    if outcome in ("registered", "existing"):
        return FixAction(finding, outcome)
    if outcome == "unregistered":
        return FixAction(finding, "unchanged", "workspace was intentionally unregistered")
    return FixAction(finding, "failed", f"registration outcome: {outcome}")
