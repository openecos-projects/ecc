"""One-shot native layout edit worker. All generated files stay in staging."""

import json
import subprocess
import sys
import time
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_PATH
from chipcompiler.engine.workspace.edit.legacy import LegacyGeometry
from chipcompiler.engine.workspace.edit.patch import canonical_patch
from chipcompiler.runtime.worker.process import (
    spawn,
    terminate_process_group,
)
from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.tools.ecc.bindings import schema_kwargs
from chipcompiler.tools.ecc.module import EccDbModule, ECCToolsModule
from chipcompiler.tools.geometry import check_version, read_manifest


def _rejected(code: str, message: str):
    return {"ok": False, "diagnostics": [{"severity": "error", "code": code, "message": message}]}


def execute(request, stage):
    if request["action"] in {
        "inspect_routes",
        "verify_routes",
        "apply_routes",
        "publish_routes",
        "restore_routes",
        "publish_macros",
    }:
        from chipcompiler.tools.ecc.eccdb_module import database_type, require_design_bundle

        require_design_bundle(Path(request["source"]))
        if request["action"] == "publish_macros":
            from chipcompiler.tools.ecc import macro_placement

            return macro_placement.stage_macro_snapshot(request, stage, database_type())

        from chipcompiler.engine.workspace.edit.route_worker import execute_routes

        return execute_routes(request, stage, database_type())

    version = request.get("geometry_schema_version")
    if version is None:
        patch = request.get("patch")
        if patch and any("shape_id" in op.get("target", {}) for op in patch["ops"]):
            return _rejected(
                "geometry_schema_unknown",
                "Cannot resolve shape_id without a valid source geometry manifest schema_version",
            )
        version = 2
    else:
        check_version(version, "geometry_schema_version")

    started = time.perf_counter()
    module = ECCToolsModule()
    if isinstance(module, EccDbModule):
        binding = module.get_ecc()
        if hasattr(binding, "eccdb"):
            raise RuntimeError(
                "Workspace wire edits require the legacy geometry backend. "
                "Use an ECCDB workspace with a published design.edb."
            )
        module = LegacyGeometry(binding)
    imported = time.perf_counter()
    if not module.init_config(request["config"], str(stage), str(stage)):
        raise ValueError("Could not initialize DB config")
    if not module.init_techlef(request["tech"]) or not module.init_lefs(request["lefs"]):
        raise ValueError("Could not initialize LEF")
    loaded = time.perf_counter()
    if not module.read_def(request["source"]):
        raise ValueError(f"Could not read DEF {request['source']}")
    action = request["action"]
    if action == "materialize":
        parsed = time.perf_counter()
        if not module.geometry_snapshot_save(
            output_dir=stage,
            thumbnail_path=None,
            clock_tree_stage=request["clock_stage"],
            clock_tree_graph=request["clock_graph"],
            **schema_kwargs(module.geometry_snapshot_save, "schema_version", version),
        ):
            raise OSError(f"Could not export geometry with schema_version={version}")
        return {
            "import": (imported - started) * 1000,
            "lef": (loaded - imported) * 1000,
            "def": (parsed - loaded) * 1000,
            "export": (time.perf_counter() - parsed) * 1000,
        }
    design = module.layout_edit_inspect()
    if action == "inspect":
        return design
    result = {}
    if action != "reset":
        patch = request["patch"]
        dbu = design["dbu_per_micron"]
        if patch["units"] == "dbu" and patch.get("dbu_per_micron", dbu) != dbu:
            return _rejected("dbu_mismatch", "Patch DBU per micron differs from the loaded design")
        patch = canonical_patch(patch, dbu)
        result = module.layout_edit_apply(
            patch,
            dry_run=action == "verify",
            **schema_kwargs(module.layout_edit_apply, "geometry_schema_version", version),
        )
        if action == "verify" or not result["ok"]:
            return result
        result["canonical_patch"] = patch
        if not module.def_save(stage / "edited.def.gz"):
            raise OSError("Could not save edited DEF")
    thumbnail = stage / "thumbnail.png" if request["thumbnail"] else None
    if not module.geometry_snapshot_save(
        stage / "geometry",
        thumbnail_path=thumbnail,
        clock_tree_stage=request["clock_stage"],
        **schema_kwargs(module.geometry_snapshot_save, "schema_version", version),
    ):
        raise OSError("Could not export geometry")
    manifest = stage / GEOMETRY_MANIFEST_PATH
    if not manifest.is_file() or (thumbnail and not thumbnail.is_file()):
        raise OSError("Geometry exporter did not produce the requested outputs")
    if read_manifest(manifest).get("schema_version") != str(version):
        raise OSError(f"Expected schema_version={version} in the exported geometry manifest")
    return result


def main():
    request = json.load(sys.stdin)
    if sys.platform == "linux":
        arm_parent_death_signal(request["parent_pid"])
    result_path = Path(request["result_path"])
    try:
        result = execute(request, result_path.parent)
    except Exception as exc:
        result = {"worker_error": str(exc)}
    result_path.write_text(json.dumps(result))
    return 0


def run_worker(request, stage):
    result_path = stage / "result.json"
    process = spawn(
        __name__, request, result_path=result_path, cwd=str(stage), stdout=subprocess.DEVNULL
    )
    try:
        code = process.wait()
    except BaseException:
        terminate_process_group(process)
        raise
    if code or not result_path.is_file():
        raise RuntimeError(f"Layout edit worker exited with status {code}")
    result = json.loads(result_path.read_text())
    if "worker_error" in result:
        raise RuntimeError(result["worker_error"])
    return result


if __name__ == "__main__":
    raise SystemExit(main())
