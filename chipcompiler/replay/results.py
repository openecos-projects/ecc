"""Freeze completion-only artifacts belonging to the current capture attempt."""

import logging
import shutil
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME, GEOMETRY_MANIFEST_PATH
from chipcompiler.data.types import SkippableStepEnum, StepEnum, inserted_step_kind
from chipcompiler.replay.analysis import collect_analysis
from chipcompiler.replay.artifacts import reference_geometry
from chipcompiler.replay.metrics import finite_metrics
from chipcompiler.replay.operations import SpefReader
from chipcompiler.replay.storage import current_artifact, read_json, sanitize_floats, within

logger = logging.getLogger(__name__)
MAX_RESULT_BYTES = 16 * 1024 * 1024


def current_metrics(
    step, started_unix_ns: int, *, path=None, workspace_dir=None, unavailable=None
) -> list:
    path = path or getattr(getattr(step, "analysis", None), "qor_metrics", None)
    if not path:
        return []
    try:
        source = current_artifact(Path(path), started_unix_ns, workspace_dir=workspace_dir)
        if source is None:
            return []
        records = read_json(source, optional_floats=True).get("metrics", [])
        # Runtime entries may still belong to the previous attempt at tool completion.
        return [metric for metric in finite_metrics(records) if metric.get("category") != "runtime"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        reason = f"{path}: {error}"
        if unavailable is not None:
            unavailable.append(reason)
        logger.warning("Replay metrics unavailable: %s", reason)
        return []


def completion_checklist(
    workspace, step, started_unix_ns: int, *, freshly_written: bool = False
) -> dict:
    path = getattr(getattr(step, "checklist", None), "path", None)
    try:
        source = (
            current_artifact(
                Path(path),
                0 if freshly_written else started_unix_ns,
                workspace_dir=workspace.directory,
            )
            if path
            else None
        )
        if source is None:
            raise ValueError("No checklist produced for this attempt")
        document = read_json(source, optional_floats=True)
        document["checklist"] = [
            item
            for item in document.get("checklist", [])
            if not item.get("step") or item["step"] == step.name
        ]
        return {key: sanitize_floats(value) for key, value in document.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return {"status": "unavailable", "checklist": [], "reason": str(error)}


def collect_results(
    step,
    directory: Path,
    started_unix_ns: int,
    workspace_dir=None,
    *,
    published_spefs: SpefReader | None = None,
) -> dict:
    unavailable: list[str] = []
    terminal_metrics = directory / "capture/placement/metrics.json"
    metrics = current_metrics(
        step,
        started_unix_ns,
        path=terminal_metrics if terminal_metrics.is_file() else None,
        workspace_dir=workspace_dir,
        unavailable=unavailable,
    )
    result: dict[str, object] = {"result_metrics": metrics, "unavailable": unavailable}
    input_manifest = directory / "input_geometry" / GEOMETRY_MANIFEST_FILENAME
    if input_manifest.is_file():
        result.update(reference_geometry(input_manifest, key="input_geometry"))
    if workspace_dir:
        geometry_manifest = getattr(getattr(step, "output", None), "geometry_manifest", None)
        output_dir = getattr(getattr(step, "output", None), "dir", None)
        if geometry_manifest is None and output_dir:
            geometry_manifest = Path(output_dir) / GEOMETRY_MANIFEST_PATH
        if geometry_manifest:
            manifest_path = Path(geometry_manifest)
            try:
                source = current_artifact(
                    manifest_path, started_unix_ns, workspace_dir=workspace_dir
                )
                if source is not None:
                    result.update(reference_geometry(source))
            except (OSError, ValueError) as error:
                result["geometry_unavailable"] = str(error)
    result.update(
        collect_analysis(
            step,
            directory,
            started_unix_ns,
            use_display="shared_geometry" in result,
            published_spefs=published_spefs,
            workspace_dir=workspace_dir,
        )
    )
    if (inserted_step_kind(step.name) or step.name) in {
        StepEnum.LEC,
        SkippableStepEnum.POST_ROUTE_LEC,
    }:
        output_json = getattr(getattr(step, "output", None), "json", None)
        if output_json:
            try:
                source = current_artifact(
                    Path(output_json), started_unix_ns, workspace_dir=workspace_dir
                )
                verdict = (
                    read_json(source, optional_floats=True).get("status", "unknown")
                    if source
                    else None
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                unavailable.append(f"{output_json}: {error}")
                verdict = "unavailable"
            if verdict is not None:
                metrics.append(
                    {
                        "id": "equivalence",
                        "display_name": "Equivalence",
                        "value": sanitize_floats(verdict),
                    }
                )
    feature = getattr(getattr(step, "feature", None), "dir", None)
    if feature:
        frozen_features = []
        for suffix in ("db.json", "step.json"):
            relative = f"subflows/results/features/{suffix}"
            if _copy_result_file(
                Path(feature) / f"{step.name}.{suffix}",
                directory / relative,
                started_unix_ns,
                workspace_dir,
                unavailable,
            ):
                frozen_features.append(relative)
        if frozen_features:
            result["result_feature_files"] = frozen_features
    if step.name != StepEnum.PLACEMENT or not feature:
        return result
    manifest = getattr(getattr(step, "output", None), "geometry_manifest", None)
    try:
        source = (
            current_artifact(Path(manifest), started_unix_ns, workspace_dir=workspace_dir)
            if manifest
            else None
        )
        if source and any(
            line.startswith("display.") for line in source.read_text(encoding="utf-8").splitlines()
        ):
            return result
    except (OSError, ValueError, KeyError, TypeError) as error:
        unavailable.append(f"{manifest}: {error}")
    # Existing map CSVs carry a layout.csv with explicit DBU rectangles. Never
    # infer grid coordinates from the image size or reuse stale maps on rerun.
    relative = "subflows/run-placement/overlays/maps"
    copied = False
    for category in sorted(Path(feature).glob("*_map")):
        try:
            if category.is_symlink():
                raise ValueError("Replay map directory is a symlink")
            if workspace_dir is not None:
                category = within(Path(workspace_dir), category)
        except (OSError, ValueError) as error:
            unavailable.append(f"{category}: {error}")
            continue
        target = directory / relative / category.name
        glayout = category / "layout.glayout"
        gdisplays = sorted(category.glob("*.gdisplay"))
        if (
            glayout.is_file()
            and gdisplays
            and _copy_result_file(
                glayout, target / glayout.name, started_unix_ns, workspace_dir, unavailable
            )
        ):
            copied = True
            for path in gdisplays:
                _copy_result_file(
                    path, target / path.name, started_unix_ns, workspace_dir, unavailable
                )
            continue
        layout = category / "layout.csv"
        if not _copy_result_file(
            layout, target / layout.name, started_unix_ns, workspace_dir, unavailable
        ):
            continue
        copied = True
        for path in category.glob("*.csv"):
            if path != layout:
                _copy_result_file(
                    path, target / path.name, started_unix_ns, workspace_dir, unavailable
                )
    if copied:
        result["maps"] = relative
    return result


def _copy_result_file(path, target, started_ns, workspace_dir, unavailable) -> bool:
    try:
        source = current_artifact(path, started_ns, workspace_dir=workspace_dir)
        if source is None:
            return False
        if source.stat().st_size > MAX_RESULT_BYTES:
            raise ValueError("Replay result exceeds the byte limit")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return True
    except (OSError, ValueError) as error:
        unavailable.append(f"{path}: {error}")
        return False
