"""Select the chip/core floorplan baseline without replacing explicit user settings."""

import hashlib
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path

from chipcompiler.data.config_params.floorplan import (
    floorplan_mode_defaults,
    is_explicit_core_margin,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.config_manifest import unmodified_derived_configs
from chipcompiler.data.workspace.tool_configs import override_paths

_CONFIGS_DIR = Path(__file__).resolve().parents[2] / "tools" / "ecc" / "configs"
_DEFAULT_IO_CELL_DEF_NAME = "io_cell_definition.json"
# Pristine shipped ics55-v2 definitions from earlier revisions (prior to pad
# "source" anchors / analog "pad_sources") so existing unmanaged workspaces
# upgrade seamlessly while user edits stay intact.
_LEGACY_SHIPPED_IO_CELL_DEF_DIGESTS: dict[str, frozenset[str]] = {
    "ics55-v2": frozenset(
        {
            "2f8398824c4ce8658c23879e928a01f394329c1556a0004e23d20142f67b6779",
            "aff06bd0c3f95590baba5fa85981fb3aa09010af3ce33993c3eecc40ab4c82d3",
        }
    ),
}
_PDN_MODE_KEYS = (
    "core_power_net",
    "core_ground_net",
    "source_mode",
    "io_core_connect",
    "global_connect",
    "stripe",
    "connect_layers",
)


def _sync_io_cell_definition_file(
    config_dir: Path | None, pdk: PDK, mode: object, definition_file_path: object
) -> None:
    if config_dir is None or not config_dir.is_dir():
        return
    candidates = [
        path
        for path in override_paths(_CONFIGS_DIR, _DEFAULT_IO_CELL_DEF_NAME, pdk, mode="io_cell")
        if path.is_file()
    ]
    if not candidates:
        return
    bundled = candidates[-1].read_bytes()
    known_digests = {hashlib.sha256(path.read_bytes()).hexdigest() for path in candidates}
    known_digests.update(_LEGACY_SHIPPED_IO_CELL_DEF_DIGESTS.get(pdk.config_variant, ()))
    workspace_file = config_dir / _DEFAULT_IO_CELL_DEF_NAME
    is_shipped = (
        workspace_file.is_file()
        and hashlib.sha256(workspace_file.read_bytes()).hexdigest() in known_digests
    )
    if mode == "io_cell" and definition_file_path == _DEFAULT_IO_CELL_DEF_NAME:
        if not workspace_file.is_file() or is_shipped:
            workspace_file.write_bytes(bundled)
    elif mode != "io_cell" and is_shipped:
        workspace_file.unlink()


def _margin_pair(value: object) -> tuple[float, float]:
    assert isinstance(value, list) and len(value) >= 2
    horizontal, vertical = value[0], value[1]
    assert isinstance(horizontal, int | float) and isinstance(vertical, int | float)
    return float(horizontal), float(vertical)


def _margin_dict(pair: tuple[float, float]) -> dict[str, float]:
    horizontal, vertical = pair
    return {
        "left_micron": horizontal,
        "right_micron": horizontal,
        "top_micron": vertical,
        "bottom_micron": vertical,
    }


def refresh_pdn_defaults(
    floorplan: dict,
    parameters: dict,
    pdk: PDK,
    *,
    config_dir: Path | None = None,
    workspace_dir: Path | None = None,
) -> None:
    overrides = parameters.get("config_overrides", {})
    patch = overrides.get("floorplan", {}) if isinstance(overrides, Mapping) else {}
    io_patch = patch.get("io_placer", {}) if isinstance(patch, Mapping) else {}
    mode = io_patch.get("mode", floorplan["io_placer"]["mode"])
    core = floorplan_mode_defaults(pdk, "auto")
    chip = floorplan_mode_defaults(pdk, "io_cell")
    selected = chip if mode == "io_cell" else core
    managed = workspace_dir is not None and "floorplan_ecc.json" in unmodified_derived_configs(
        workspace_dir
    )

    pdn = floorplan["pdn_generator"]
    explicit_pdn = patch.get("pdn_generator", {}) if isinstance(patch, Mapping) else {}
    for name in _PDN_MODE_KEYS:
        param = f"floorplan.pdn_generator.{name}"
        if name in explicit_pdn:
            if isinstance(explicit_pdn[name], dict):
                pdn[name] = deepcopy(explicit_pdn[name])
            continue
        if managed or name not in pdn or pdn[name] in (core[param], chip[param]):
            pdn[name] = deepcopy(selected[param])

    io_cell = floorplan["io_placer"].setdefault("io_cell", {})
    explicit_io_cell = io_patch.get("io_cell", {}) if isinstance(io_patch, Mapping) else {}
    def_param = "floorplan.io_placer.io_cell.definition_file_path"
    if "definition_file_path" not in explicit_io_cell and (
        managed
        or "definition_file_path" not in io_cell
        or io_cell["definition_file_path"] in (core[def_param], chip[def_param])
    ):
        io_cell["definition_file_path"] = selected[def_param]
    effective_def = explicit_io_cell.get(
        "definition_file_path", io_cell.get("definition_file_path")
    )
    _sync_io_cell_definition_file(config_dir, pdk, mode, effective_def)

    if not is_explicit_core_margin(parameters):
        core_pair = _margin_pair(core["floorplan.core_margin"])
        chip_pair = _margin_pair(chip["floorplan.core_margin"])
        selected_pair = chip_pair if mode == "io_cell" else core_pair
        die_margin = floorplan.get("die_builder", {}).get("margin")
        if managed or die_margin in (
            _margin_dict((2.0, 2.0)),
            _margin_dict(core_pair),
            _margin_dict(chip_pair),
        ):
            floorplan.setdefault("die_builder", {})["margin"] = _margin_dict(selected_pair)
