"""Live, read-only signoff evidence shared by gates and package collection."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.analysis.qor import sta as sta_qor
from chipcompiler.analysis.signoff.readiness import checker_evidence as checker_evidence
from chipcompiler.analysis.signoff.readiness import configured_corners
from chipcompiler.analysis.signoff.readiness import reconcile_checker_qor as reconcile_checker_qor
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.signoff.evidence import resolve_step_dir
from chipcompiler.data.signoff.models import SignoffLineageContext
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import POST_HARDEN_GDS_STEPS
from chipcompiler.storage.artifacts.freshness import (
    evaluate_workspace_freshness as evaluate_workspace_freshness,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.path import resolve_relative_child

from .models import FinalGdsResult

_FlowRows = Sequence[Mapping[str, Any]]
_INCOMPLETE = "timing_models_incomplete"


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def resolve_final_gds(
    dirs: StepDirectories, flow_steps: _FlowRows, design: str, lineage: SignoffLineageContext
) -> FinalGdsResult:
    states = {name: step.state for name, step in lineage.resolved_steps.items()}
    states.update({s["name"]: s["state"] for s in flow_steps})
    enabled = (s for s in reversed(POST_HARDEN_GDS_STEPS) if states.get(s, "Skipped") != "Skipped")
    name = next(enabled, "filler")
    local = set(dirs.by_step)
    step, owner, inherited = resolve_step_dir(dirs.root, dirs, lineage, name, local_steps=local)
    path = step / "output" / f"{design}_{name}.gds"
    metadata_valid = True
    if name in POST_HARDEN_GDS_STEPS:
        summary = step / "feature" / f"{name}.step.json"
        if summary.is_file():
            payload = json_read(summary)
            candidate = resolve_relative_child(step, step / "output", payload.get("output_gds"))
            metadata_valid = bool(payload) and (
                "output_gds" not in payload
                or payload["output_gds"] is None
                or candidate is not None
            )
            if candidate is not None:
                path = candidate
    if name not in states:
        status, reason = "unknown", "final_gds_unavailable"
    elif states[name] != "Success":
        status, reason = "fail", f"final_gds_{name}_incomplete"
    elif not metadata_valid:
        status, reason = "fail", "final_gds_metadata_invalid"
    elif not _nonempty(path):
        status, reason = "fail", "final_gds_missing"
    else:
        status, reason = "pass", "artifact_available"
    return FinalGdsResult(name, path, step.parent, owner, inherited, status, reason)


def check_harden_timing_models(
    harden_dir: Path, sta_config_path: Path | None = None, *, design: str, top_module: str = ""
) -> str:
    catalog = harden_dir / "output/timing_models"
    if catalog.is_symlink():
        return _INCOMPLETE
    if not catalog.is_dir():
        items = json_read(harden_dir / CHECKLIST_FILENAME).get("checklist", [])
        recorded = {i.get("id") for i in items if isinstance(i, dict)}
        if "artifact.harden.timing_models" not in recorded:
            default = harden_dir / "output" / f"{design}_harden.lib"
            return "legacy_default_only" if _nonempty(default) else _INCOMPLETE
    manifest = json_read(catalog / "manifest.json")
    models = manifest.get("models")
    if manifest.get("schema_version") != 2 or not isinstance(models, list) or not models:
        return _INCOMPLETE
    model_stem = top_module or design
    if not model_stem or Path(model_stem).name != model_stem:
        return _INCOMPLETE
    seen_files: set[tuple[int, int]] = set()
    covered = set()
    for model in models:
        if not isinstance(model, dict):
            return _INCOMPLETE
        corner, rc = model.get("corner"), model.get("rc_corner")
        if not isinstance(corner, str) or not isinstance(rc, str) or "temperature" not in model:
            return _INCOMPLETE
        scenario_dir = sta_qor.sta_artifact_directory(catalog, corner, model["temperature"], rc)
        if scenario_dir is None or scenario_dir.is_symlink() or scenario_dir.parent.is_symlink():
            return _INCOMPLETE
        for key, filename in (
            ("path", f"{model_stem}.lib"),
            ("min_path", f"{model_stem}_min.lib"),
        ):
            # Delivery preserves the producer's relative paths, not local directory aliases.
            candidate = scenario_dir / filename
            if model.get(key) != str(candidate.relative_to(catalog)):
                return _INCOMPLETE
            if candidate.is_symlink() or not candidate.is_file():
                return _INCOMPLETE
            st = candidate.stat()
            identity = (st.st_dev, st.st_ino)
            if st.st_size <= 0 or identity in seen_files:
                return _INCOMPLETE
            seen_files.add(identity)
        covered.add(scenario_dir)
    expected = configured_corners(sta_config_path, catalog) if sta_config_path else []
    return "complete" if all(path in covered for _, path in expected) else _INCOMPLETE
