"""Publication policy for iSTA run artifacts.

iSTA writes timing reports to ``<work_dir>/timing_reporter`` and the SDF to
``<work_dir>/sdf_writer``. Power reporting belongs to the separate iPW
``power_analysis`` step. This module validates the timing outputs and publishes
them to the per-corner report/feature directories.
"""

import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path

from chipcompiler.analysis.qor.sta import (
    configured_sta_artifact_directories,
    sta_artifact_directory,
)
from chipcompiler.data.artifacts.names import (
    POST_SYNTHESIS_STA_CORNER,
    STA_MIN_REPORT_FILENAMES,
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step.cleanup import (
    discard_step_analysis_and_checklist,
    unlink_owned_file,
    validated_step_subdir,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.utility import JsonObject, json_read_object, json_write
from chipcompiler.utility.compressed_io import (
    compress_file_atomic,
    link_or_copy_atomic,
)
from chipcompiler.utility.path import optional_path

STA_REQUIRED_STRUCTURED_FILENAMES = (STA_QOR_SUMMARY_FILENAME,)
STA_PUBLISHED_CORNERS_FILENAME = "sta_published_corners.json"
_CornerKey = tuple[str, str]
_STA_REPORT_FILENAMES = frozenset(
    {
        *STA_REPORT_FILENAMES,
        "timing_max.rpt",
        "timing_min.rpt",
        *STA_MIN_REPORT_FILENAMES,
        STA_POWER_REPORT_FILENAME,
    }
)
_STA_STRUCTURED_FILENAMES = frozenset(
    {STA_QOR_SUMMARY_FILENAME, STA_TIMING_PATHS_FILENAME, STA_POWER_SUMMARY_FILENAME}
)


def copy_sta_artifact(source_path: Path, destination_dir: Path) -> None:
    link_or_copy_atomic(source_path, destination_dir / source_path.name)


def _is_sta_report_file(path: Path) -> bool:
    name = path.name
    return (
        not path.is_symlink()
        and path.is_file()
        and (name in _STA_REPORT_FILENAMES or name.endswith((".sdf", ".sdf.gz")))
    )


def _is_sta_structured_file(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and (path.name in _STA_STRUCTURED_FILENAMES or path.suffix == ".gdisplay")
    )


def discard_sta_outputs(directory) -> None:
    """Discard known STA outputs in an explicit destination, not user reports."""
    root = optional_path(directory)
    if root is None or root.is_symlink() or not root.is_dir():
        return
    for path in root.iterdir():
        if _is_sta_report_file(path) or _is_sta_structured_file(path):
            path.unlink()


def discard_synthesis_sta_outputs(step: WorkspaceStep) -> None:
    """A skipped or failed rerun must not publish timing or power from a previous attempt."""
    for root in (step.feature.dir, step.report.dir):
        if root and not root.is_symlink():
            discard_sta_outputs(root / POST_SYNTHESIS_STA_CORNER)


def _rmdir_if_empty(directory: Path) -> bool:
    if directory.is_symlink():
        return False
    try:
        directory.rmdir()
        return True
    except OSError:
        return False


def _safe_segment(value: object) -> bool:
    return (
        isinstance(value, str)
        and value not in {"", ".", ".."}
        and not any(char in value for char in ("/", "\\", "\x00"))
    )


def _corner_key_from_label(raw: object) -> _CornerKey | None:
    if not isinstance(raw, str):
        return None
    corner, _, rc = raw.partition("/")
    return (corner, rc) if _safe_segment(corner) and _safe_segment(rc) else None


def _corner_key_from_path(raw: object) -> _CornerKey | None:
    # Extract names only. Never open a path supplied by legacy metadata.
    if not isinstance(raw, str) or "\x00" in raw:
        return None
    parts = raw.replace("\\", "/").split("/")
    if ".." in parts:
        return None
    for index, part in enumerate(parts):
        if part not in {"report", "feature"}:
            continue
        tail = parts[index + 1 :]
        if len(tail) in (2, 3) and all(map(_safe_segment, tail)):
            return tail[0], tail[1]
    return None


def _normalized_corner_keys(corners: Iterable[object]) -> frozenset[_CornerKey]:
    return frozenset(key for raw in corners if (key := _corner_key_from_label(raw)) is not None)


def _corner_labels(keys: Iterable[_CornerKey]) -> list[str]:
    return sorted(f"{corner}/{rc}" for corner, rc in keys)


def _read_metadata(path: Path | str | None, root: Path | None) -> JsonObject:
    target = optional_path(path)
    if root is None or target is None or target.parent != root or target.is_symlink():
        return JsonObject()
    return json_read_object(target)


def read_sta_published_corners(feature_dir: Path | str | None) -> tuple[_CornerKey, ...] | None:
    """Distinguish an authoritative empty manifest from missing or invalid metadata."""
    root = validated_step_subdir(feature_dir, None)
    if root is None:
        return None
    manifest = _read_metadata(root / STA_PUBLISHED_CORNERS_FILENAME, root)
    corners = manifest.get("corners")
    if manifest.get_number("schema_version") != 1 or not isinstance(corners, list):
        return None
    return tuple(sorted(_normalized_corner_keys(corners)))


def sta_signoff_item_corners(items: Iterable[object]) -> tuple[str, ...]:
    labels = []
    for raw in items:
        item = JsonObject(raw)
        corner = item.get_str("corner")
        rc = item.get_str("rcx_corner")
        if corner and rc:
            directory = sta_artifact_directory(Path(), corner, item.get("temperature"), rc)
            if directory is not None:
                labels.append(directory.as_posix())
    return tuple(labels)


def record_sta_published_corners(step: WorkspaceStep, corners: Iterable[str]) -> None:
    """Persist ownership before allowing a corner to publish any artifacts."""
    keys = _normalized_corner_keys(corners)
    if not keys:
        return
    step_root = optional_path(getattr(step, "directory", None))
    feature_dir = optional_path(getattr(step.feature, "dir", None))
    if (
        feature_dir is None
        or not _safe_segment(feature_dir.name)
        or feature_dir.is_symlink()
        or (step_root is not None and (step_root.is_symlink() or feature_dir.parent != step_root))
    ):
        raise OSError(f"Invalid STA feature directory: {feature_dir}")
    feature_dir.mkdir(parents=True, exist_ok=True)
    path = feature_dir / STA_PUBLISHED_CORNERS_FILENAME
    if path.is_symlink():
        raise OSError(f"Refusing to write symlinked STA manifest: {path}")
    merged = keys.union(read_sta_published_corners(feature_dir) or ())
    if not json_write(path, {"schema_version": 1, "corners": _corner_labels(merged)}):
        raise OSError(f"Failed to write STA manifest: {path}")


def _configured_corner_keys(
    workspace: Workspace | None, step: WorkspaceStep
) -> frozenset[_CornerKey]:
    if workspace is None:
        return frozenset()
    key = StepEnum.STA.value
    if key not in workspace.config:
        path = workspace_config_key_path(workspace.directory, key)
        if path is None:
            return frozenset()
        workspace = replace(workspace, config={key: path})
    root = step.feature.dir or step.report.dir or Path()
    directories = configured_sta_artifact_directories(workspace, root)
    return _normalized_corner_keys(label for label, _ in directories)


def _legacy_corner_keys(step: WorkspaceStep) -> frozenset[_CornerKey]:
    root = optional_path(step.directory)
    if root is None or root.is_symlink():
        return frozenset()
    feature_dir = validated_step_subdir(step.feature.dir, root)
    analysis_dir = validated_step_subdir(step.analysis.dir, root)
    sta = _read_metadata(step.feature.step, feature_dir).get_obj("sta")
    timing = _read_metadata(getattr(step.analysis, "sta_timing_issues", None), analysis_dir)
    metrics = _read_metadata(step.analysis.qor_metrics or step.analysis.metrics, analysis_dir)
    checklist = _read_metadata(step.checklist.path or root / CHECKLIST_FILENAME, root)

    labels = [*sta.get_list("loaded_corners"), *sta.get_list("missing_corners")]
    labels.extend(timing.get_list("missing_corners"))
    paths = list(timing.get_list("source_files"))
    for entry in map(JsonObject, sta.get_obj("signoff_metrics").get_list("corners")):
        labels.append(entry.get("sta_corner"))
        paths.append(entry.get("summary_file"))
    for artifact in map(JsonObject, timing.get_list("artifact_paths")):
        labels.append(artifact.get("corner"))
        paths.extend((artifact.get("report_dir"), artifact.get("feature_dir")))
    for metric in map(JsonObject, metrics.get_list("metrics")):
        labels.append(metric.get("corner"))
        paths.append(metric.get_obj("source").get("path"))
    for item in map(JsonObject, checklist.get_list("checklist")):
        paths.extend(JsonObject(evidence).get("path") for evidence in item.get_list("evidence"))
    return _normalized_corner_keys(labels).union(
        key for path in paths if (key := _corner_key_from_path(path)) is not None
    )


def preserve_sta_published_corners(step: WorkspaceStep) -> None:
    """Keep legacy ownership evidence across checklist regeneration."""
    if keys := _legacy_corner_keys(step):
        record_sta_published_corners(step, _corner_labels(keys))


def stage_sta_evidence(step_dir: Path, staging: Path) -> None:
    """Seal the corner manifest and its owned files with the successful attempt."""
    from chipcompiler.storage.generation.verify import copy_file_to_staging_nofollow

    feature = step_dir / "feature"
    corners = read_sta_published_corners(feature)
    if not corners:
        raise ValueError("Successful STA requires a published corner manifest")
    manifest = feature / STA_PUBLISHED_CORNERS_FILENAME
    copy_file_to_staging_nofollow(staging, manifest.relative_to(step_dir).parts, manifest)
    for root, owned in (
        (feature, _is_sta_structured_file),
        (step_dir / "report", _is_sta_report_file),
    ):
        for directory in _corner_directories(root, corners):
            for path in directory.iterdir():
                if owned(path):
                    copy_file_to_staging_nofollow(staging, path.relative_to(step_dir).parts, path)


def _corner_directories(root: Path, corners: Iterable[_CornerKey]) -> Iterator[Path]:
    if root.is_symlink():
        return
    for corner, rc in corners:
        parent = validated_step_subdir(root / corner, root)
        if parent is not None and (directory := validated_step_subdir(parent / rc, parent)):
            yield directory


def _discard_corner_files(
    root: Path, corners: Iterable[_CornerKey], is_owned: Callable[[Path], bool]
) -> None:
    for rc_dir in _corner_directories(root, corners):
        corner_dir = rc_dir.parent
        for path in rc_dir.iterdir():
            if is_owned(path):
                path.unlink()
        if _rmdir_if_empty(rc_dir):
            _rmdir_if_empty(corner_dir)


def _discard_legacy_traces(directory: Path, *, archived: bool) -> None:
    # The engine archives serial scratch traces with their relative paths intact.
    suffix = ".json.gz" if archived else ".json"
    for path in directory.glob(f"*.rpt{suffix}"):
        unlink_owned_file(path)
    wire_paths = validated_step_subdir(directory / "wire_paths", directory)
    if wire_paths is not None:
        for path in wire_paths.glob(f"*{suffix}"):
            unlink_owned_file(path)
        _rmdir_if_empty(wire_paths)
    if archived:
        _rmdir_if_empty(directory)


def _discard_sta_startup_files(step: WorkspaceStep, step_root: Path | None) -> None:
    log_dir = validated_step_subdir(getattr(getattr(step, "log", None), "dir", None), step_root)
    if log_dir is not None:
        for path in log_dir.glob("sta-corner-*.log"):
            unlink_owned_file(path)

    # Otherwise a parallel run could republish scratch traces from an earlier serial run.
    data = getattr(step, "data", None)
    data_dir = validated_step_subdir(getattr(data, "dir", None), step_root)
    if data_dir is not None:
        steps = getattr(data, "steps", None) or {}
        scratch = validated_step_subdir(steps.get(StepEnum.STA.value) or data_dir / "sta", data_dir)
        if scratch is not None:
            _discard_legacy_traces(scratch, archived=False)


def discard_sta_step_artifacts(
    step: WorkspaceStep,
    *,
    workspace: Workspace | None = None,
    corners: Iterable[str] = (),
    clear_corner_logs: bool = False,
) -> None:
    """Discard published results, including corners no longer in the signoff set."""
    step_root = optional_path(getattr(step, "directory", None))
    if step_root is not None and step_root.is_symlink():
        return

    report_dir = validated_step_subdir(step.report.dir, step_root)
    feature_dir = validated_step_subdir(step.feature.dir, step_root)
    explicit = _normalized_corner_keys(corners)
    owned = explicit.union(
        read_sta_published_corners(feature_dir) or (),
        _legacy_corner_keys(step),
        _configured_corner_keys(workspace, step),
    )
    if report_dir is not None:
        _discard_corner_files(report_dir, owned, _is_sta_report_file)
        for name in ("db", "step"):
            unlink_owned_file(getattr(step.report, name, None), expected_parent=report_dir)

    if feature_dir is not None:
        _discard_corner_files(feature_dir, owned, _is_sta_structured_file)
        unlink_owned_file(feature_dir / STA_PUBLISHED_CORNERS_FILENAME)
        for name in ("db", "step", "map"):
            unlink_owned_file(getattr(step.feature, name, None), expected_parent=feature_dir)
        archive = validated_step_subdir(feature_dir / "sta", feature_dir)
        if archive is not None:
            _discard_legacy_traces(archive, archived=True)

    discard_step_analysis_and_checklist(step)
    if clear_corner_logs:
        _discard_sta_startup_files(step, step_root)


def run_sta_attempt(
    step: WorkspaceStep,
    execute: Callable[[], bool],
    *,
    workspace: Workspace | None = None,
    corners: Iterable[str] = (),
) -> bool:
    """Publish results only on success, but keep this attempt's diagnostic logs."""
    explicit = _normalized_corner_keys(corners)
    explicit_labels = _corner_labels(explicit)
    discard_sta_step_artifacts(
        step, workspace=workspace, corners=explicit_labels, clear_corner_logs=True
    )
    planned = _configured_corner_keys(workspace, step) | explicit
    succeeded = False
    try:
        if planned:
            record_sta_published_corners(step, _corner_labels(planned))
        succeeded = execute()
        return succeeded
    finally:
        if not succeeded:
            discard_sta_step_artifacts(
                step, workspace=workspace, corners=explicit_labels, clear_corner_logs=False
            )


def discard_sta_run_outputs(work_dir, report_dir, feature_dir, modes) -> None:
    # Stale native scratch files must not mask a failed run. In published
    # destinations, clear only known STA artifacts for the requested modes.
    work_root = Path(work_dir)
    for temp_subdirectory in ("timing_reporter", "sdf_writer"):
        temp_dir = work_root / temp_subdirectory
        if temp_dir.is_dir():
            for stale_path in temp_dir.iterdir():
                if stale_path.is_file():
                    stale_path.unlink()
    if "report" in modes:
        discard_sta_outputs(report_dir)
    if "structured" in modes:
        discard_sta_outputs(feature_dir)


def publish_sta_artifacts(
    work_dir: str | os.PathLike[str],
    report_dir: str | os.PathLike[str],
    feature_dir: str | os.PathLike[str],
    modes: tuple[str, ...],
    *,
    output_sdf: bool = True,
) -> None:
    """Validate iSTA outputs under work_dir and copy them to the corner directories."""
    timing_report_dir = Path(work_dir) / "timing_reporter"
    if not timing_report_dir.is_dir():
        raise FileNotFoundError(
            f"iSTA timing reporter output directory does not exist: {timing_report_dir}"
        )

    source_paths = [path for path in timing_report_dir.iterdir() if path.is_file()]
    report_paths = [path for path in source_paths if path.suffix not in {".json", ".gdisplay"}]
    structured_paths = [path for path in source_paths if path.suffix in {".json", ".gdisplay"}]

    # Validate every requested mode before mutating any destination, so a
    # failed run cannot leave a partially updated artifact set behind.
    sdf_paths: list[Path] = []
    if "report" in modes and not report_paths:
        raise FileNotFoundError("iSTA did not produce requested text reports")
    if "report" in modes and output_sdf:
        sdf_paths = sorted((Path(work_dir) / "sdf_writer").glob("*.sdf"))
        if not sdf_paths:
            raise FileNotFoundError(
                f"iSTA did not produce an SDF file in {Path(work_dir) / 'sdf_writer'}"
            )
    if "structured" in modes:
        names = {path.name for path in structured_paths}
        missing = [name for name in STA_REQUIRED_STRUCTURED_FILENAMES if name not in names]
        if missing:
            raise FileNotFoundError(
                f"iSTA did not produce requested structured artifacts: {', '.join(missing)}"
            )
    published_sources: list[Path] = []
    published_targets: list[Path] = []
    try:
        if "report" in modes:
            report_root = Path(report_dir)
            for source_path in report_paths:
                copy_sta_artifact(source_path, report_root)
                published_targets.append(report_root / source_path.name)
                published_sources.append(source_path)
            for sdf_path in sdf_paths:
                target = report_root / f"{sdf_path.name}.gz"
                compress_file_atomic(sdf_path, target, verify=True)
                published_targets.append(target)
                published_sources.append(sdf_path)
        if "structured" in modes:
            feature_root = Path(feature_dir)
            for source_path in structured_paths:
                copy_sta_artifact(source_path, feature_root)
                published_targets.append(feature_root / source_path.name)
                published_sources.append(source_path)
    except Exception:
        # Publication is all-or-nothing: a partial set left behind by a
        # failed run must not remain visible as current artifacts, while the
        # native scratch sources remain intact for inspection.
        for target in published_targets:
            unlink_owned_file(target)
        if "report" in modes:
            discard_sta_outputs(report_dir)
        if "structured" in modes:
            discard_sta_outputs(feature_dir)
        raise
    for source_path in published_sources:
        source_path.unlink(missing_ok=True)
