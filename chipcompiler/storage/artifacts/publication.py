"""Retain routing, timing and placement evidence consumed outside the step."""

from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.utility import json_write
from chipcompiler.utility.compressed_io import compress_file_atomic, move_file_atomic
from chipcompiler.utility.route_guide import layer_directions

_DEBUG = (
    "midplace_handoff.json",
    "repair_buffering_stage*.json",
    "repair_buffering_profile.json",
    "*_inflation_s5b1.json",
    "*_inflation_s5b1_terminal.json",
    "*_placement_debug_summary.json",
    "diff_sizing_summary.json",
    "diff_buffering_summary.json",
    "diff_opt_summary.json",
    "sizing.json",
    "snapshot.json",
)


def _publish_routing(data: Path, routing: Path, log: Path) -> None:
    logs = sorted(data.rglob("rt.log"))
    if logs:
        move_file_atomic(logs[0], log)
    for early in sorted(data.rglob("early_router")):
        guide = early / "route.guide"
        if guide.is_file():
            document = {
                "schema_version": 1,
                "source": "early_router/route.guide",
                "layers": layer_directions(guide),
            }
            if not json_write(routing / "layer_directions.json.gz", document):
                raise OSError(f"Cannot publish layer directions from {guide}")
        cells = early / "gcell.info"
        if cells.is_file():
            compress_file_atomic(cells, routing / "gcell.info.gz", remove_source=True)
        for demand in early.glob("net_map_*.csv"):
            supply = demand.with_name(demand.name.replace("net_map_", "supply_map_", 1))
            if supply.is_file():
                for path in (demand, supply):
                    compress_file_atomic(path, routing / f"{path.name}.gz", remove_source=True)
    for path in data.rglob("route_native_demand_capacity*.json*"):
        if path.suffix in {".json", ".jsonl"}:
            compress_file_atomic(path, routing / f"{path.name}.gz", remove_source=True)


def publish_step_artifacts(step) -> None:
    if not step.directory:
        return
    root = Path(step.directory)
    data = root / "data"
    if root.is_symlink() or not data.is_dir() or data.is_symlink():
        return
    feature = root / "feature"
    if feature.is_symlink() or (root / "log").is_symlink():
        raise ValueError("Cannot publish step artifacts through symlinked directories")
    if step.name in {StepEnum.MACRO_PLACEMENT, StepEnum.PLACEMENT, StepEnum.CTS, StepEnum.ROUTING}:
        for path in data.rglob("*.json"):
            if any(path.match(pattern) for pattern in _DEBUG):
                target = feature / "debug" / path.relative_to(data)
                compress_file_atomic(path, target.with_suffix(".json.gz"), remove_source=True)
    if (data / "rt").is_dir():
        _publish_routing(data / "rt", feature / "routing", root / "log/rt.log")
    # Older iSTA emits the path report and wire traces only in scratch.
    sta = data / "sta"
    for path in [*sta.glob("*.rpt.json"), *(sta / "wire_paths").glob("*.json")]:
        target = feature / "sta" / path.relative_to(sta)
        compress_file_atomic(path, target.with_suffix(".json.gz"), remove_source=True)
