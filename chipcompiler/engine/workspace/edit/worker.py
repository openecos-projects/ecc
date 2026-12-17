"""One-shot native layout edit worker. All generated files stay in staging."""

import json
import subprocess
import sys
from pathlib import Path

from chipcompiler.engine.worker import arm_parent_death_signal, spawn, terminate_process_group
from chipcompiler.engine.workspace.edit.patch import canonical_patch
from chipcompiler.tools.ecc.module import ECCToolsModule


def execute(request, stage):
    if request["action"] == "inspect_routes":
        from chipcompiler.tools.ecc.eccdb_module import database_type

        return database_type().open_binary(request["source"]).info()
    if request["action"] in {"publish_routes", "restore_routes"}:
        from chipcompiler.tools.ecc.eccdb_module import database_type
        from chipcompiler.tools.ecc.route_snapshot import stage_route_snapshot

        return stage_route_snapshot(request, stage, database_type())

    if request["action"] == "publish_macros":
        from chipcompiler.tools.ecc.eccdb_module import database_type
        from chipcompiler.tools.ecc.macro_placement import stage_macro_snapshot

        return stage_macro_snapshot(request, stage, database_type())

    module = ECCToolsModule()
    if hasattr(getattr(module, "ecc", None), "eccdb"):
        raise RuntimeError(
            "Workspace wire edits require the legacy geometry backend. "
            "Use the standalone ECCDB viewer with a separate output snapshot."
        )
    module.init_config(request["config"], str(stage), str(stage))
    module.init_techlef(request["tech"])
    module.init_lefs(request["lefs"])
    if not module.read_def(request["source"]):
        raise ValueError(f"Could not read DEF {request['source']}")
    design = module.layout_edit_inspect()
    action = request["action"]
    if action == "inspect":
        return design
    result = {}
    if action != "reset":
        patch = request["patch"]
        dbu = design["dbu_per_micron"]
        if patch["units"] == "dbu" and patch.get("dbu_per_micron", dbu) != dbu:
            return {
                "ok": False,
                "diagnostics": [
                    {
                        "severity": "error",
                        "code": "dbu_mismatch",
                        "message": "Patch DBU per micron differs from the loaded design",
                    }
                ],
            }
        patch = canonical_patch(patch, dbu)
        result = module.layout_edit_apply(patch, dry_run=action == "verify")
        if action == "verify" or not result["ok"]:
            return result
        result["canonical_patch"] = patch
        if not module.def_save(stage / "edited.def.gz"):
            raise OSError("Could not save edited DEF")
    thumbnail = stage / "thumbnail.png" if request["thumbnail"] else None
    if not module.geometry_snapshot_save(
        stage / "geometry", thumbnail_path=thumbnail, clock_tree_stage=request["clock_stage"]
    ):
        raise OSError("Could not export geometry")
    if not (stage / "geometry/geometry.manifest").is_file() or (
        thumbnail and not thumbnail.is_file()
    ):
        raise OSError("Geometry exporter did not produce the requested outputs")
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
