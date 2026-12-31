"""Physical abstracts and timing models for every selected signoff scenario."""

import shutil
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.analysis.diagnostics.origin import harden_export, tool_error
from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.corner_runner import check_cancelled, corner_workers, run_corner_pool
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.design_input import require_design_input
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.utility import json_write
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.path import require_path

from .gds_provenance import reuse_filler_gds


@dataclass(frozen=True)
class HardenCornerJob:
    work_dir: Path
    feature_dir: Path
    log_path: Path
    output_lib_path: Path
    output_min_lib_path: Path
    config: str
    lib_paths: tuple[str, ...]
    min_lib_paths: tuple[str, ...]
    sdc_path: Path
    spef_path: str
    design_name: str
    corner: str
    temperature: int | float | str
    rc: str

    @property
    def supervision(self) -> Corner:
        return Corner("harden", self.corner, self.rc, str(self.temperature))

    @property
    def liberty_key(self) -> tuple[str, ...]:
        return self.lib_paths + self.min_lib_paths

    @property
    def label(self) -> str:
        return f"{self.corner}/{self.rc}"


def _prepare_harden_jobs(
    workspace: Workspace, step: EccStep, items: list[dict], sta_config: str, model_root: Path
) -> list[HardenCornerJob]:
    design_name = workspace.design.top_module or workspace.design.name
    work_root = step.data.steps[StepEnum.STA.value]
    jobs = []
    scenarios = set()
    destinations = set()
    for index, item in enumerate(items):
        corner, temperature, rc = item["corner"], item["temperature"], item["rcx_corner"]
        model_dir = sta_artifact_directory(model_root, corner, temperature, rc)
        assert model_dir is not None
        if (corner, rc) in scenarios or model_dir in destinations:
            raise tool_error(
                "harden.export_failed",
                "timing_lib",
                "harden",
                f"Duplicate Harden corner: {corner}/{rc}",
                {"reason": "duplicate_corner", "path": str(model_dir)},
            )
        scenarios.add((corner, rc))
        destinations.add(model_dir)
        work_dir = work_root / model_dir.relative_to(model_root)
        sdc = step_tcl_path(workspace, step, corner=corner, rc=rc)
        job = HardenCornerJob(
            work_dir=work_dir,
            feature_dir=work_dir / "feature",
            log_path=(step.log.dir or work_dir) / f"harden-corner-{index}.log",
            output_lib_path=model_dir / f"{design_name}.lib",
            output_min_lib_path=model_dir / f"{design_name}_min.lib",
            config=sta_config,
            lib_paths=tuple(item["liberty_files"]),
            min_lib_paths=tuple(item.get("min_liberty_files", [])),
            sdc_path=require_path(sdc, f"Harden SDC for {corner}/{rc}"),
            spef_path=item["spef_file"],
            design_name=design_name,
            corner=corner,
            temperature=temperature,
            rc=rc,
        )
        if not job.lib_paths:
            raise ValueError(f"No Liberty libraries for Harden corner {job.label}")
        for path in (job.sdc_path, job.spef_path, *job.liberty_key):
            if not Path(path).is_file():
                raise tool_error(
                    "harden.export_failed",
                    "timing_lib",
                    "harden",
                    f"Missing timing input for Harden corner {job.label}: {path}",
                    {"reason": "missing_input", "path": str(path)},
                )
        jobs.append(job)

    for job in jobs:
        if job.work_dir.exists():
            shutil.rmtree(job.work_dir)
        job.feature_dir.mkdir(parents=True)
        job.log_path.parent.mkdir(parents=True, exist_ok=True)
    return jobs


def _run_harden_job(module: ECCToolsModule, job: HardenCornerJob) -> None:
    from chipcompiler.replay.events import export_phase

    with export_phase("lib", str(job.output_lib_path)):
        module.write_timing_model(
            output_lib_path=job.output_lib_path,
            output_min_lib_path=job.output_min_lib_path,
            config=job.config,
            output_dir=job.work_dir,
            lib_paths=list(job.lib_paths),
            min_lib_paths=list(job.min_lib_paths),
            sdc_path=job.sdc_path,
            spef_path=job.spef_path,
            design_name=job.design_name,
        )


def _validate_timing_model(job: HardenCornerJob) -> None:
    for path in (job.output_lib_path, job.output_min_lib_path):
        if not path.is_file() or path.stat().st_size == 0:
            raise tool_error(
                "harden.export_failed",
                "timing_lib",
                "harden",
                f"Harden did not produce a timing model: {path}",
                {"reason": "output_missing", "path": str(path)},
                kind="outputs_missing",
            )


def _export_timing_models(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    items: list[dict],
    sta_config: str,
    model_root: Path,
) -> list[HardenCornerJob]:
    with harden_export("timing_lib", str(model_root)):
        jobs = _prepare_harden_jobs(workspace, step, items, sta_config, model_root)
        workers = corner_workers(workspace)
        if workers > 1 and len(jobs) > 1:
            run_corner_pool(
                require_design_input(workspace, step),
                _run_harden_job,
                jobs,
                workers,
                lambda: check_cancelled(workspace),
            )
            for job in jobs:
                _validate_timing_model(job)
            return jobs

    for job in jobs:
        check_cancelled(workspace)
        with harden_export("timing_lib", str(job.output_lib_path)):
            _run_harden_job(ecc_module, job)
        _validate_timing_model(job)
    check_cancelled(workspace)
    return jobs


def export_harden_views(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    items: list[dict],
    sta_config: str,
) -> bool:
    from chipcompiler.replay.events import export_phase

    if step.output.lib is None:
        raise tool_error(
            "harden.export_failed",
            "timing_lib",
            "harden",
            "Harden Liberty output is not configured",
            {"reason": "missing_output_path"},
        )
    if not workspace.pdk.mapping_file:
        raise tool_error(
            "harden.export_failed",
            "gds_merge",
            "harden",
            "Cannot harden without a PDK GDS layer map",
            {"reason": "missing_pdk_layermap"},
        )

    default_lib = Path(step.output.lib)
    model_root = default_lib.parent / "timing_models"
    # These are this step's generated models, never input macro libraries.
    # A failed or narrowed rerun must not leave a stale delivery catalog.
    default_lib.unlink(missing_ok=True)
    if model_root.exists():
        shutil.rmtree(model_root)
    model_root.mkdir(parents=True)
    jobs = _export_timing_models(workspace, step, ecc_module, items, sta_config, model_root)
    models = []
    typical_model = None
    for job in jobs:
        models.append(
            {
                "corner": job.corner,
                "temperature": job.temperature,
                "rc_corner": job.rc,
                "analysis_mode": "max",
                "path": str(job.output_lib_path.relative_to(model_root)),
                "min_path": str(job.output_min_lib_path.relative_to(model_root)),
                "source_libraries": list(job.lib_paths),
                "source_min_libraries": list(job.min_lib_paths),
                "sdc": str(job.sdc_path),
                "spef": job.spef_path,
            }
        )
        if job.corner == "TYP" and job.rc == "TYPICAL":
            typical_model = job.output_lib_path

    with (
        harden_export("abstract_lef", str(step.output.lef or "")),
        export_phase("lef", str(step.output.lef or "")),
    ):
        if ecc_module.write_abstract_lef(output_lef_path=step.output.lef or "") is False:
            raise RuntimeError(f"Harden failed to export abstract LEF: {step.output.lef}")
    with (
        harden_export("gds_merge", str(step.output.gds or "")),
        export_phase("gds", str(step.output.gds or "")),
    ):
        reused = reuse_filler_gds(workspace, step)
        saved = reused or ecc_module.gds_save(
            output_path=step.output.gds or "", layer_map_path=workspace.pdk.mapping_file
        )
        if saved is False:
            if not Path(workspace.pdk.mapping_file).is_file():
                raise tool_error(
                    "harden.export_failed",
                    "gds_merge",
                    "harden",
                    "Harden failed to export GDS: PDK layer map is missing",
                    {"path": str(workspace.pdk.mapping_file), "reason": "missing_pdk_layermap"},
                )
            raise RuntimeError(f"Harden failed to export GDS: {step.output.gds}")
    assert typical_model is not None
    with harden_export("timing_lib", str(default_lib)):
        link_or_copy_atomic(typical_model, default_lib)
    if not json_write(model_root / "manifest.json", {"schema_version": 2, "models": models}):
        raise tool_error(
            "harden.export_failed",
            "timing_lib",
            "harden",
            "Failed to publish Harden timing-model manifest",
            {"path": str(model_root / "manifest.json")},
            kind="tool_error",
        )
    return reused
