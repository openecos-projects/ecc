"""Publication policy for iEMIR's native report artifacts."""

import hashlib
import json
import os
import shutil
from pathlib import Path

EMIR_REPORTER_DIRECTORY = "emir_reporter"


def discard_ir_snapshot(data_dir: str | Path, geometry_manifest: str | Path | None) -> None:
    """Remove derived IR results before a rerun, including failed attempts."""
    if geometry_manifest is not None:
        root = Path(geometry_manifest).parent / "ir"
        for name in ("ir_drop.json", ".ir_drop.json.tmp"):
            (root / name).unlink(missing_ok=True)
    reporter = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    for pattern in ("ir_drop.json", "ir-*.gdisplay", "em-*.gdisplay", "*.tmp"):
        for path in reporter.glob(pattern):
            path.unlink(missing_ok=True)


def publish_ir_snapshot(data_dir: str | Path, geometry_manifest: str | Path) -> None:
    """Bind native structured IR samples to the just-saved geometry snapshot."""
    reporter = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    if any(reporter.glob("*.gdisplay")):
        return  # Native binary assets are bound by the shared geometry publisher.
    source = reporter / "ir_drop.json"
    if not source.is_file():
        return  # Older ecc-tools runtimes still publish their textual reports.
    manifest = Path(geometry_manifest)
    if not manifest.is_file():
        raise FileNotFoundError(f"EMIR geometry snapshot is missing: {manifest}")
    document = json.loads(source.read_text())
    fields = dict(line.split("=", 1) for line in manifest.read_text().splitlines() if "=" in line)
    if (
        document.get("schema") != "ecos.emir.ir.v1"
        or document.get("coordinate_unit") != "dbu"
        or document.get("dbu_per_micron") != int(fields["dbu_per_micron"])
    ):
        raise ValueError("IR spatial data and geometry have incompatible units")
    document["geometry_manifest_sha256"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
    target = manifest.parent / "ir" / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(document, separators=(",", ":"), allow_nan=False))
    temporary.replace(target)


def refresh_ir_snapshot(step) -> None:
    """Rebind legacy IR when another reporter updated the shared geometry manifest."""
    manifest = step.output.geometry_manifest
    if manifest and (Path(manifest).parent / "ir/ir_drop.json").is_file():
        publish_ir_snapshot(step.data.steps["emir"], manifest)


def publish_emir_reports(data_dir: str | Path, report_dir: str | Path) -> None:
    """Publish native iEMIR reports into report_dir without duplicating large blobs."""
    reporter_dir = Path(data_dir) / EMIR_REPORTER_DIRECTORY
    if not reporter_dir.is_dir():
        raise FileNotFoundError(f"iEMIR report directory does not exist: {reporter_dir}")

    report_paths = sorted(path for path in reporter_dir.rglob("*") if path.is_file())
    if not report_paths:
        raise FileNotFoundError(f"iEMIR did not produce any reports in {reporter_dir}")

    has_binary_display = any(path.suffix == ".gdisplay" for path in report_paths)
    report_root = Path(report_dir)
    for source_path in report_paths:
        if source_path.suffix in {".gdisplay", ".tmp"}:
            continue
        if has_binary_display and source_path.name == "ir_drop.json":
            continue
        target_path = report_root / source_path.relative_to(reporter_dir)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = target_path.with_name(f".{target_path.name}.tmp")
        temporary_path.unlink(missing_ok=True)
        try:
            os.link(source_path, temporary_path)
        except OSError:
            shutil.copy2(source_path, temporary_path)
        temporary_path.replace(target_path)
