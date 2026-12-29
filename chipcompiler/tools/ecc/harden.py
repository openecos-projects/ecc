"""Physical abstracts and timing models for every selected signoff scenario."""

import shutil
from pathlib import Path

from chipcompiler.analysis.diagnostics.origin import harden_export, tool_error
from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.utility import json_write
from chipcompiler.utility.compressed_io import link_or_copy_atomic

from .gds_provenance import reuse_filler_gds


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
    models = []
    typical_model = None
    for item in items:
        corner, temperature, rc = item["corner"], item["temperature"], item["rcx_corner"]
        model_dir = sta_artifact_directory(model_root, corner, temperature, rc)
        work_dir = sta_artifact_directory(
            step.data.steps[StepEnum.STA.value], corner, temperature, rc
        )
        assert model_dir is not None and work_dir is not None
        if work_dir.exists():
            shutil.rmtree(work_dir)
        model_path = model_dir / f"{workspace.design.top_module or workspace.design.name}.lib"
        min_model_path = model_path.with_name(f"{model_path.stem}_min.lib")
        sdc = step_tcl_path(workspace, step, corner=corner, rc=rc)
        assert sdc is not None
        with harden_export("timing_lib", str(model_path)), export_phase("lib", str(model_path)):
            ecc_module.write_timing_model(
                output_lib_path=model_path,
                output_min_lib_path=min_model_path,
                config=sta_config,
                output_dir=work_dir,
                lib_paths=item["liberty_files"],
                min_lib_paths=item.get("min_liberty_files", []),
                sdc_path=sdc,
                spef_path=item["spef_file"],
                design_name=workspace.design.top_module or workspace.design.name,
            )
        for path in (model_path, min_model_path):
            if not path.is_file() or path.stat().st_size == 0:
                raise tool_error(
                    "harden.export_failed",
                    "timing_lib",
                    "harden",
                    f"Harden did not produce a timing model: {path}",
                    {"reason": "output_missing", "path": str(path)},
                    kind="outputs_missing",
                )
        models.append(
            {
                "corner": corner,
                "temperature": temperature,
                "rc_corner": rc,
                "analysis_mode": "max",
                "path": str(model_path.relative_to(model_root)),
                "min_path": str(min_model_path.relative_to(model_root)),
                "source_libraries": item["liberty_files"],
                "source_min_libraries": item.get("min_liberty_files", []),
                "sdc": str(sdc),
                "spef": item["spef_file"],
            }
        )
        if corner == "TYP" and rc == "TYPICAL":
            typical_model = model_path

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
