import os
import shutil
import tempfile
from pathlib import Path

from chipcompiler.data import Workspace
from chipcompiler.engine import EngineFlow, SignoffPackageOptions
from chipcompiler.engine.signoff.assessment import assessment_steps, build_signoff_assessment
from chipcompiler.engine.signoff.collector import SignoffPackageCollector
from chipcompiler.engine.signoff.final_gds import FinalGdsVerdict
from chipcompiler.engine.signoff.freshness import SignoffFreshnessVerdict
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, resolve_signoff_lineage
from chipcompiler.engine.signoff.qor_truth import SignoffQorTruth


class SignoffExportError(RuntimeError):
    pass


class SignoffAdditionalFileError(SignoffExportError):
    """An additional file cannot be placed in the collected signoff package."""


def inspect_signoff_package(workspace, *, resolve_lineage: bool = True) -> dict:
    """Return the current Signoff Assessment without mutating the Workspace."""
    if not getattr(workspace, "directory", None):
        return build_signoff_assessment(workspace, resolve_lineage=resolve_lineage)
    lineage = resolve_signoff_lineage(workspace, resolve_lineage=resolve_lineage)
    return inspect_resolved_signoff(workspace, lineage)


def inspect_resolved_signoff(
    workspace,
    lineage: SignoffLineageContext,
    final_gds: FinalGdsVerdict | None = None,
    freshness: SignoffFreshnessVerdict | None = None,
    qor_truth: SignoffQorTruth | None = None,
) -> dict:
    """Discover the same resources as export without refreshing or writing evidence."""
    checklist = None
    steps = assessment_steps(workspace)
    if (
        isinstance(workspace, Workspace)
        and steps
        and all(
            isinstance(row.get("name"), str) and isinstance(row.get("tool"), str) for row in steps
        )
    ):
        options = SignoffPackageOptions(
            archive=False,
            materialize=False,
            refresh_analysis=False,
            resolve_lineage=lineage.resolve_lineage,
        )
        try:
            result = SignoffPackageCollector(workspace).collect(
                options,
                lineage=lineage,
                final_gds=final_gds,
                freshness=freshness,
                qor_truth=qor_truth,
            )
            checklist = result.checklist
        except (FileNotFoundError, ValueError):
            # Partial workspaces may only have a saved home checklist.
            pass
    return build_signoff_assessment(workspace, checklist=checklist, lineage=lineage)


def export_signoff_package_archive(
    workspace,
    output_path: str,
    additional_files: list[dict[str, str]] | None = None,
    *,
    include_debug: bool = False,
    resolve_lineage: bool = True,
) -> str:
    raw_destination = Path(output_path).expanduser()
    destination = raw_destination.parent.resolve() / raw_destination.name

    with tempfile.TemporaryDirectory(prefix="ecc-signoff-") as temporary_root:
        try:
            result = EngineFlow(workspace).collect_signoff_package(
                SignoffPackageOptions(
                    output_dir=temporary_root,
                    archive=False,
                    include_debug=include_debug,
                    materialize=True,
                    refresh_analysis=False,
                    resolve_lineage=resolve_lineage,
                )
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SignoffExportError(str(exc)) from exc
        if not result.ok:
            missing = ", ".join(result.missing_required) or "unknown required resources"
            gate_details = [
                item["summary"]
                for item in (result.checklist or {}).get("checklist", [])
                if item["blocked"]
                and item["category"] in {"quality_gate", "freshness"}
                and item["summary"]
            ]
            if gate_details:
                missing += ": " + "; ".join(dict.fromkeys(gate_details))
            raise SignoffExportError(f"signoff package is incomplete: {missing}")
        if not result.package_dir:
            raise SignoffExportError("signoff package directory was not created")

        package_dir = Path(result.package_dir)
        if not package_dir.is_dir():
            raise SignoffExportError("signoff package directory was not created")

        if additional_files is not None and not isinstance(additional_files, list):
            raise SignoffExportError("additional_files must be a list")
        if additional_files:
            for file_info in additional_files:
                if not isinstance(file_info, dict):
                    raise SignoffExportError("additional file entries must be objects")
                archive_path = file_info.get("archivePath")
                content = file_info.get("content")
                if not isinstance(archive_path, str) or not archive_path:
                    raise SignoffExportError("additional file entries require archivePath")
                if not isinstance(content, str):
                    raise SignoffExportError("additional file entries require string content")
                try:
                    path = _additional_file_path(package_dir, archive_path)
                    _require_unused_path(package_dir, path, archive_path)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if _has_symlink_parent(package_dir, path):
                        raise SignoffAdditionalFileError("additional file path contains a symlink")
                    path.write_text(content, encoding="utf-8")
                except SignoffExportError:
                    raise
                except (OSError, ValueError, TypeError) as exc:
                    raise SignoffExportError(str(exc)) from exc

        archive = package_dir.with_suffix(".tar.gz")
        import tarfile

        with tarfile.open(archive, "w:gz") as tar:
            tar.add(package_dir, arcname=package_dir.name)

        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, staged_name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
        )
        os.close(descriptor)
        staged_path = Path(staged_name)
        try:
            shutil.copy2(archive, staged_path)
            os.replace(staged_path, destination)
        finally:
            staged_path.unlink(missing_ok=True)

    return str(destination)


def _additional_file_path(package_dir: Path, archive_path: str) -> Path:
    if not archive_path or "\x00" in archive_path:
        raise SignoffAdditionalFileError("additional file path must name a relative file")
    relative = Path(archive_path)
    if relative == Path(".") or relative.is_absolute() or ".." in relative.parts:
        raise SignoffAdditionalFileError(
            "additional file path must stay inside the signoff package"
        )
    try:
        destination = (package_dir / relative).resolve()
    except (OSError, ValueError) as exc:
        raise SignoffAdditionalFileError("additional file path must name a relative file") from exc
    if not destination.is_relative_to(package_dir.resolve()):
        raise SignoffAdditionalFileError(
            "additional file path must stay inside the signoff package"
        )
    return destination


def _require_unused_path(package_dir: Path, path: Path, archive_path: str) -> None:
    """Additional files are added next to the collected package, never in place of it.

    The deliverables and the manifest.json that records their sizes and
    digests are already materialized here. A path that exists, or that runs
    through an existing file, would replace one of them (or an earlier
    additional file) while the manifest keeps describing the original.
    """
    current = package_dir.resolve()
    for component in path.relative_to(current).parts:
        current /= component
        if os.path.lexists(current) and not (current != path and current.is_dir()):
            raise SignoffAdditionalFileError(
                f"additional file path is already used by the signoff package: {archive_path}"
            )


def _has_symlink_parent(package_dir: Path, path: Path) -> bool:
    current = package_dir
    for component in path.relative_to(package_dir).parts:
        current /= component
        if current.is_symlink():
            return True
    return False
