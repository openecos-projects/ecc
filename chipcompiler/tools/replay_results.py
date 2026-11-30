"""Freeze completion-only artifacts belonging to the current capture attempt."""

import logging
import shutil
from pathlib import Path

from chipcompiler.data.types import SkippableStepEnum, StepEnum, inserted_step_kind
from chipcompiler.tools.replay_analysis import collect_analysis
from chipcompiler.tools.replay_artifacts import reference_geometry
from chipcompiler.tools.replay_metrics import finite_metrics
from chipcompiler.tools.replay_storage import read_json, sanitize_floats, within

logger = logging.getLogger(__name__)


def current_metrics(step, started_unix_ns: int, *, path=None, unavailable=None) -> list:
    path = path or getattr(getattr(step, "analysis", None), "qor_metrics", None)
    if not path:
        return []
    try:
        path = Path(path)
        if not path.is_file() or path.stat().st_mtime_ns < started_unix_ns:
            return []
        records = read_json(path, optional_floats=True).get("metrics", [])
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
        if (
            not path
            or not Path(path).is_file()
            or (not freshly_written and Path(path).stat().st_mtime_ns < started_unix_ns)
        ):
            raise ValueError("No checklist produced for this attempt")
        document = read_json(within(Path(workspace.directory), Path(path)), optional_floats=True)
        document["checklist"] = [
            item
            for item in document.get("checklist", [])
            if not item.get("step") or item["step"] == step.name
        ]
        return {key: sanitize_floats(value) for key, value in document.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return {"status": "unavailable", "checklist": [], "reason": str(error)}


def collect_results(step, directory: Path, started_unix_ns: int, workspace_dir=None) -> dict:
    unavailable = []
    terminal_metrics = directory / "capture/placement/metrics.json"
    metrics = current_metrics(
        step,
        started_unix_ns,
        path=terminal_metrics if terminal_metrics.is_file() else None,
        unavailable=unavailable,
    )
    result: dict[str, object] = {"result_metrics": metrics, "unavailable": unavailable}
    if workspace_dir:
        geometry_manifest = getattr(getattr(step, "output", None), "geometry_manifest", None)
        output_dir = getattr(getattr(step, "output", None), "dir", None)
        if geometry_manifest is None and output_dir:
            geometry_manifest = Path(output_dir) / "geometry/geometry.manifest"
        if geometry_manifest:
            manifest_path = Path(geometry_manifest)
            workspace_path = Path(workspace_dir).resolve()
            try:
                resolved = manifest_path.resolve()
                if resolved.is_file() and resolved.stat().st_mtime_ns >= started_unix_ns:
                    within(workspace_path, resolved)
                    result.update(reference_geometry(resolved))
            except (OSError, ValueError) as error:
                result["geometry_unavailable"] = str(error)
    result.update(
        collect_analysis(step, directory, started_unix_ns, use_display="shared_geometry" in result)
    )
    if (inserted_step_kind(step.name) or step.name) in {
        StepEnum.LEC,
        SkippableStepEnum.POST_ROUTE_LEC,
    }:
        output_json = getattr(getattr(step, "output", None), "json", None)
        if (
            output_json
            and Path(output_json).is_file()
            and Path(output_json).stat().st_mtime_ns >= started_unix_ns
        ):
            try:
                verdict = read_json(Path(output_json), optional_floats=True).get(
                    "status", "unknown"
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                unavailable.append(f"{output_json}: {error}")
                verdict = "unavailable"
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
            source = Path(feature) / f"{step.name}.{suffix}"
            if source.is_file() and source.stat().st_mtime_ns >= started_unix_ns:
                if workspace_dir:
                    source = within(Path(workspace_dir), source)
                if source.stat().st_size > 16 * 1024 * 1024:
                    continue
                relative = f"subflows/results/features/{suffix}"
                target = directory / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                frozen_features.append(relative)
        if frozen_features:
            result["result_feature_files"] = frozen_features
    if step.name != StepEnum.PLACEMENT or not feature:
        return result
    manifest = getattr(getattr(step, "output", None), "geometry_manifest", None)
    try:
        if (
            manifest
            and Path(manifest).is_file()
            and any(
                line.startswith("display.")
                for line in Path(manifest).read_text(encoding="utf-8").splitlines()
            )
        ):
            return result
    except (OSError, ValueError, KeyError, TypeError) as error:
        unavailable.append(f"{manifest}: {error}")
    # Existing map CSVs carry a layout.csv with explicit DBU rectangles. Never
    # infer grid coordinates from the image size or reuse stale maps on rerun.
    relative = "subflows/run-placement/overlays/maps"
    copied = False
    for category in sorted(Path(feature).glob("*_map")):
        layout = category / "layout.csv"
        if not layout.is_file() or layout.stat().st_mtime_ns < started_unix_ns:
            continue
        for path in category.glob("*.csv"):
            if path.is_file() and path.stat().st_mtime_ns >= started_unix_ns:
                target = directory / relative / category.name / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                copied = True
    if copied:
        result["maps"] = relative
    return result
