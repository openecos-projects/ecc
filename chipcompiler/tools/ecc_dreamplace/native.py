"""Open and persist the authoritative native DreamPlace database."""

import importlib
from pathlib import Path

from chipcompiler.utility import json_write


def database_api(database):
    module = type(database).__module__
    if module not in {"ecc_py.eccdb", "ecc_tools_bin.ecc_py.eccdb"}:
        return None
    api = importlib.import_module(module)
    return api if isinstance(database, api.Database) else None


def _native_api():
    try:
        from ecc_py import eccdb
    except ImportError:
        from ecc_tools_bin.ecc_py import eccdb
    return eccdb


def load_database(workspace, step):
    api = _native_api()
    lef = [path for path in [workspace.pdk.tech, *workspace.pdk.lefs] if path]
    if step.input.def_:
        return api.open_lef_def(lef, step.input.def_)
    if step.input.verilog:
        return api.open_lef_verilog(lef, step.input.verilog, workspace.design.name)
    raise ValueError("EccDB placement requires a DEF or Verilog input")


def _write(path, func):
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        func(path)


def save_placement(database, step):
    import numpy as np
    from dreamplace.ops.placeio_eccdb.place_io import write_def

    table = database_api(database).PlaceSession(database).physical_table()
    info = database.info()
    scale = info["dbu_per_micron"]
    die = database.floorplan.die_bounds
    die_w, die_h = (die.ur_x - die.ll_x) / scale, (die.ur_y - die.ll_y) / scale
    core_w, core_h = (table.xh - table.xl) / scale, (table.yh - table.yl) / scale
    summary = {
        "Design Information": {"design_name": info["name"], "eda_tool": "eccdb"},
        "Design Layout": {
            "design_dbu": scale,
            "die_bounding_width": die_w,
            "die_bounding_height": die_h,
            "die_area": die_w * die_h,
            "core_bounding_width": core_w,
            "core_bounding_height": core_h,
            "core_area": core_w * core_h,
        },
        "Design Statis": {
            "num_instances": info["instances"],
            "num_iopins": info["block_terms"],
            "num_nets": info["regular_nets"],
            "num_pdn": info["special_nets"],
        },
    }
    if step.feature.map:
        x = table.node_x[table.pin2node_map] + table.pin_offset_x
        y = table.node_y[table.pin2node_map] + table.pin_offset_y
        refs = table.flat_net2pin_map
        starts = table.flat_net2pin_start_map[:-1]
        hpwl = 0
        if starts.size:
            for coordinate in (x[refs], y[refs]):
                hpwl += np.sum(
                    np.maximum.reduceat(coordinate, starts)
                    - np.minimum.reduceat(coordinate, starts),
                    dtype=np.float64,
                )
        _write(step.feature.map, lambda path: json_write(path, {"Wirelength": {"HPWL": int(hpwl)}}))
    _write(step.feature.db, lambda path: json_write(path, summary))
    _write(step.output.def_, lambda path: write_def(database, path))
    _write(step.output.verilog, database.write_verilog)
    _write(step.output.image, database.render_thumbnail_png)
    return True
