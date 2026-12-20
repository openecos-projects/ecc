"""Apply and replay route changes only inside the one-shot edit worker."""

from pathlib import Path

from chipcompiler.tools.ecc.eccdb_module import require_design_bundle
from chipcompiler.tools.ecc.route_snapshot import (
    export_route_outputs,
    stage_route_snapshot,
    validate_translation,
)

from .patch import canonical_patch, validate_patch


def _apply(database, patch, step):
    dbu = database.info()["dbu_per_micron"]
    patch = validate_patch(patch, step)
    if patch.get("dbu_per_micron", dbu) != dbu:
        raise ValueError("Patch DBU per micron differs from the loaded design")
    # Rounding to DBU can collapse an edge or turn a positive width into zero.
    canonical = validate_patch(canonical_patch(patch, dbu), step)
    if not canonical["ops"]:
        raise ValueError("Empty route patch")
    result = database.apply_route_patch(canonical["ops"])
    if result["applied_count"] != len(canonical["ops"]):
        raise ValueError("Incomplete route patch")
    return result, canonical


def _equal_archives(before, after):
    with before.open("rb") as left, after.open("rb") as right:
        while block := left.read(1024 * 1024):
            if right.read(len(block)) != block:
                return False
        return not right.read(1)


def _restore(request, stage, db_type):
    # A matching ledger hash alone does not prove that a backup belongs to the
    # same design. Replay forward over each pair, including mixed CLI/Native saves.
    checkpoints = request["checkpoints"]
    candidate = stage / "candidate.edb"
    before, after = stage / "before.edb", stage / "after.edb"
    current = Path(request["source"])
    db_type.open_binary(current).write_binary(after, codec="none")
    count = 0
    for i in reversed(range(len(checkpoints))):
        record = checkpoints[i]
        path = stage / f"before-{i}.edb" if i else candidate
        require_design_bundle(path)
        database = db_type.open_binary(path)
        database.write_binary(before, codec="none")
        if "patch" in record:
            result, _ = _apply(database, record["patch"], request["step"])
            replay = stage / "replay.edb"
            database.write_binary(replay, codec="none")
            if not _equal_archives(replay, after):
                raise ValueError("Route patch does not reproduce the saved design")
            applied = result["applied_count"]
        else:
            # Validate the restored coordinates, not just the ones being undone.
            applied = validate_translation(
                db_type.open_binary(after), after, before, request["step"]
            )
        if applied != record["applied_count"]:
            raise ValueError("Unexpected route change count")
        count += applied
        before.replace(after)
    # Preserve the exact codec and bytes referenced by the remaining history.
    candidate.replace(stage / "design.edb")
    return {"applied_count": count}


def execute_routes(request, stage, db_type):
    action = request["action"]
    source = Path(request["source"])
    if action == "publish_routes":
        return stage_route_snapshot(request, stage, db_type)
    if action == "restore_routes":
        result = _restore(request, stage, db_type)
    else:
        database = db_type.open_binary(source)
        if action == "inspect_routes":
            info = database.info()
            if request.get("net") is not None:
                info["shapes"] = database.route_shapes(request["domain"], request["net"])
            return info
        result, patch = _apply(database, request["patch"], request["step"])
        if action == "verify_routes":
            return {**result, "ok": True, "dry_run": True}
        database.write_binary(stage / "design.edb", codec=request["codec"])
        result["canonical_patch"] = patch
        del database
    export_route_outputs(request, stage, db_type)
    return result
