"""Select the chip/core floorplan baseline without replacing explicit user settings."""

from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from shutil import copyfile

from chipcompiler.data.config_params.floorplan import floorplan_mode_defaults
from chipcompiler.data.pdk import PDK

from .tool_configs import PDK_ROOT_CONFIG_DIR

_IO_CELL_DEFINITION_FILENAME = "io_cell_definition.json"
_PDN_MODE_KEYS = (
    "core_power_net",
    "core_ground_net",
    "io_core_connect",
    "global_connect",
    "stripe",
    "connect_layers",
)


def _margin_pair(value: object) -> tuple[float, float]:
    if (
        isinstance(value, Sequence)
        and not isinstance(value, str | bytes)
        and len(value) == 2
        and isinstance(value[0], int | float)
        and isinstance(value[1], int | float)
    ):
        return float(value[0]), float(value[1])
    raise TypeError(f"expected [horizontal, vertical] margin pair, got {value!r}")


def _margin_dict(pair: tuple[float, float]) -> dict[str, float]:
    return {
        "left_micron": pair[0],
        "right_micron": pair[0],
        "top_micron": pair[1],
        "bottom_micron": pair[1],
    }


def _is_explicit_param(parameters: dict, param: str) -> bool:
    recorded = parameters.get("_param_sources")
    if isinstance(recorded, dict) and param in recorded:
        return True
    journal = parameters.get("workspace_param_overrides")
    return isinstance(journal, list) and any(
        isinstance(item, dict) and item.get("key") == param for item in journal
    )


def _bundled_io_cell_definition(pdk: PDK) -> Path | None:
    configs_dir = Path(__file__).resolve().parents[2] / "tools" / "ecc" / "configs"
    candidates: list[Path] = []
    if pdk.config_variant:
        candidates.append(
            configs_dir / "pdk" / pdk.config_variant / "io_cell" / _IO_CELL_DEFINITION_FILENAME
        )
    if pdk.root is not None:
        ecc_dir = pdk.root / PDK_ROOT_CONFIG_DIR / "ecc"
        candidates.append(ecc_dir / _IO_CELL_DEFINITION_FILENAME)
        candidates.append(ecc_dir / "io_cell" / _IO_CELL_DEFINITION_FILENAME)
    for path in reversed(candidates):
        if path.is_file():
            return path
    return None


def _sync_io_cell_definition_file(
    pdk: PDK, mode: object, definition_path: object, config_dir: Path | None
) -> None:
    if config_dir is None:
        return
    bundled = _bundled_io_cell_definition(pdk)
    if bundled is None:
        return
    workspace_file = config_dir / _IO_CELL_DEFINITION_FILENAME
    if mode == "io_cell" and definition_path == _IO_CELL_DEFINITION_FILENAME:
        if not workspace_file.is_file() or workspace_file.read_bytes() != bundled.read_bytes():
            copyfile(bundled, workspace_file)
    elif (
        mode != "io_cell"
        and workspace_file.is_file()
        and workspace_file.read_bytes() == bundled.read_bytes()
    ):
        workspace_file.unlink()


def refresh_pdn_defaults(
    floorplan: dict,
    parameters: dict,
    pdk: PDK,
    *,
    config_dir: Path | None = None,
) -> bool:
    patch = parameters.get("config_overrides", {}).get("floorplan", {})
    mode = patch.get("io_placer", {}).get("mode", floorplan["io_placer"]["mode"])
    core = floorplan_mode_defaults(pdk, "auto")
    chip = floorplan_mode_defaults(pdk, "io_cell")
    selected = chip if mode == "io_cell" else core

    pdn = floorplan["pdn_generator"]
    explicit_pdn = patch.get("pdn_generator", {})
    for name in _PDN_MODE_KEYS:
        param = f"floorplan.pdn_generator.{name}"
        if name in explicit_pdn:
            if isinstance(explicit_pdn[name], dict) and pdn.get(name) in (core[param], chip[param]):
                pdn[name] = deepcopy(explicit_pdn[name])
            continue
        if name not in pdn or pdn[name] in (core[param], chip[param]):
            pdn[name] = deepcopy(selected[param])

    io_cell = floorplan["io_placer"].setdefault("io_cell", {})
    explicit_io_cell = patch.get("io_placer", {}).get("io_cell", {})
    def_param = "floorplan.io_placer.io_cell.definition_file_path"
    if "definition_file_path" not in explicit_io_cell and (
        "definition_file_path" not in io_cell
        or io_cell["definition_file_path"] in (core[def_param], chip[def_param])
    ):
        io_cell["definition_file_path"] = selected[def_param]
    effective_def = explicit_io_cell.get(
        "definition_file_path", io_cell.get("definition_file_path")
    )
    _sync_io_cell_definition_file(pdk, mode, effective_def, config_dir)

    margin_param = "floorplan.core_margin"
    core_margin = core[margin_param]
    chip_margin = chip[margin_param]
    selected_margin = selected[margin_param]
    core_pair = _margin_pair(core_margin)
    chip_pair = _margin_pair(chip_margin)
    selected_pair = _margin_pair(selected_margin)
    margin_baselines = (core_margin, chip_margin)
    margin_changed = False
    if not _is_explicit_param(parameters, margin_param):
        core_section = parameters.get("core")
        if isinstance(core_section, dict) and core_section.get("margin") in margin_baselines:
            updated_margin = deepcopy(selected_margin)
            if core_section.get("margin") != updated_margin:
                core_section["margin"] = updated_margin
                margin_changed = True
        die_margin = floorplan.get("die_builder", {}).get("margin")
        if isinstance(die_margin, dict) and die_margin in (
            _margin_dict(core_pair),
            _margin_dict(chip_pair),
        ):
            floorplan["die_builder"]["margin"] = _margin_dict(selected_pair)
    return margin_changed
