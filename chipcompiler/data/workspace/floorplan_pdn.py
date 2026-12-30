"""Select the chip/core floorplan baseline without replacing explicit user settings."""

import hashlib
import json
from collections.abc import Collection, Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chipcompiler.data.config_params.floorplan import (
    floorplan_mode_defaults,
    is_explicit_core_margin,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.config_manifest import (
    derived_config_manifest_path,
    recorded_auto_bondpad_lef,
    set_recorded_auto_bondpad_lef,
    unmodified_derived_configs,
)
from chipcompiler.utility import json_read, json_read_object, json_write

if TYPE_CHECKING:
    from chipcompiler.data.workspace.models import Workspace

_DEFAULT_IO_CELL_DEF_NAME = "io_cell_definition.json"
# Pristine shipped ics55-v2 definitions from earlier revisions so existing
# unmanaged workspaces upgrade seamlessly while user edits stay intact.
_LEGACY_SHIPPED_IO_CELL_DEF_DIGESTS: dict[str, frozenset[str]] = {
    "ics55-v2": frozenset(
        {
            "2f8398824c4ce8658c23879e928a01f394329c1556a0004e23d20142f67b6779",
            "aff06bd0c3f95590baba5fa85981fb3aa09010af3ce33993c3eecc40ab4c82d3",
            "e946860c6bb64c3e3564dde8d776b22f2527a47762136e39fb340e65f5de580a",
            "6b986f280994c4bebe40e6c73ef75f90bb581a96c03e4925274b29babca1ca6c",
            "c1d376b78f3259384d4fc288af4fb7eff9a7ca934e9118877cb397ea47a7c32b",
            "a5ba2c65253e66f23d33fefccf16c7833d8675b734416e799df4dac4286a9a4f",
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
    "ring",
    "connect_layers",
)
_ICS55_V2_STAGGERED_BONDPAD_MARGIN = 150.0
_ICS55_V2_STAGGERED_BONDPAD_RING_MARGIN = 165.0


def _retire_legacy_io_cell_definition_file(config_dir: Path | None, pdk: PDK) -> bool:
    """Remove pristine pre-inlining ``io_cell_definition.json`` files while keeping user edits.

    Returns True when a user-modified ``io_cell_definition.json`` is present and must remain active.
    """
    if config_dir is None or not config_dir.is_dir():
        return False
    workspace_file = config_dir / _DEFAULT_IO_CELL_DEF_NAME
    if not workspace_file.is_file():
        return False
    known_digests = _LEGACY_SHIPPED_IO_CELL_DEF_DIGESTS.get(pdk.config_variant, frozenset())
    digest = hashlib.sha256(workspace_file.read_bytes()).hexdigest()
    if digest in known_digests:
        workspace_file.unlink()
        return False
    return True


def _ics55_v2_bondpad_margin(
    io_cell: Mapping[str, Any],
    explicit_io_cell: object,
    pdn: Mapping[str, Any],
    explicit_pdn: Mapping[str, Any],
) -> float | None:
    bp_patch = explicit_io_cell.get("bond_pad", {}) if isinstance(explicit_io_cell, Mapping) else {}
    bp_cur = io_cell.get("bond_pad", {})
    if isinstance(bp_patch, Mapping) and "enable" in bp_patch:
        enabled = bool(bp_patch.get("enable"))
    else:
        enabled = bool(bp_cur.get("enable", False)) if isinstance(bp_cur, Mapping) else False
    if not enabled:
        return None
    eff_ring = explicit_pdn.get("ring", pdn.get("ring", []))
    return (
        _ICS55_V2_STAGGERED_BONDPAD_RING_MARGIN
        if isinstance(eff_ring, list) and len(eff_ring) > 0
        else _ICS55_V2_STAGGERED_BONDPAD_MARGIN
    )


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
    reset_pdn_keys: Collection[str] = (),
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

    hand_edited_mesh = (
        json_read_object(derived_config_manifest_path(workspace_dir)).get_list(
            "hand_edited_pdn_mesh"
        )
        if workspace_dir is not None and managed
        else []
    )
    pdn = floorplan["pdn_generator"]
    explicit_pdn = patch.get("pdn_generator", {}) if isinstance(patch, Mapping) else {}
    for name in _PDN_MODE_KEYS:
        param = f"floorplan.pdn_generator.{name}"
        if name in explicit_pdn:
            if isinstance(explicit_pdn[name], dict):
                pdn[name] = deepcopy(explicit_pdn[name])
            continue
        reset = name in reset_pdn_keys or (managed and name not in hand_edited_mesh)
        if reset or name not in pdn or pdn[name] in (core[param], chip[param]):
            pdn[name] = deepcopy(selected[param])

    io_cell = floorplan["io_placer"].setdefault("io_cell", {})
    explicit_io_cell = io_patch.get("io_cell", {}) if isinstance(io_patch, Mapping) else {}
    def_param = "floorplan.io_placer.io_cell.definition_file_path"
    inline_def_param = "floorplan.io_placer.io_cell.definition"
    keep_user_legacy_file = _retire_legacy_io_cell_definition_file(config_dir, pdk)

    if "definition_file_path" not in explicit_io_cell:
        cur_def_path = io_cell.get("definition_file_path")
        if cur_def_path == _DEFAULT_IO_CELL_DEF_NAME and keep_user_legacy_file:
            if mode != "io_cell":
                io_cell["definition_file_path"] = selected[def_param]
        elif (
            managed
            or "definition_file_path" not in io_cell
            or cur_def_path in (core[def_param], chip[def_param], _DEFAULT_IO_CELL_DEF_NAME)
        ):
            io_cell["definition_file_path"] = selected[def_param]

    effective_def = explicit_io_cell.get(
        "definition_file_path", io_cell.get("definition_file_path", "")
    )

    if "definition" in explicit_io_cell:
        if isinstance(explicit_io_cell["definition"], dict):
            io_cell["definition"] = deepcopy(explicit_io_cell["definition"])
    elif (
        managed
        or "definition" not in io_cell
        or io_cell["definition"] in (core[inline_def_param], chip[inline_def_param])
    ):
        io_cell["definition"] = (
            {}
            if isinstance(effective_def, str) and effective_def
            else deepcopy(selected[inline_def_param])
        )

    if not is_explicit_core_margin(parameters):
        core_pair = _margin_pair(core["floorplan.core_margin"])
        chip_pair = _margin_pair(chip["floorplan.core_margin"])
        selected_pair = chip_pair if mode == "io_cell" else core_pair
        if mode == "io_cell" and pdk.config_variant == "ics55-v2":
            min_bp_margin = _ics55_v2_bondpad_margin(io_cell, explicit_io_cell, pdn, explicit_pdn)
            if min_bp_margin is not None:
                selected_pair = (
                    max(selected_pair[0], min_bp_margin),
                    max(selected_pair[1], min_bp_margin),
                )
        die_margin = floorplan.get("die_builder", {}).get("margin")
        system_margins = (
            _margin_dict((2.0, 2.0)),
            _margin_dict(core_pair),
            _margin_dict(chip_pair),
            _margin_dict((_ICS55_V2_STAGGERED_BONDPAD_MARGIN, _ICS55_V2_STAGGERED_BONDPAD_MARGIN)),
            _margin_dict(
                (_ICS55_V2_STAGGERED_BONDPAD_RING_MARGIN, _ICS55_V2_STAGGERED_BONDPAD_RING_MARGIN)
            ),
        )
        if managed or die_margin in system_margins:
            floorplan.setdefault("die_builder", {})["margin"] = _margin_dict(selected_pair)


def read_native_bondpad_settings(
    floorplan_path: Path | None,
    *,
    strict: bool = False,
) -> tuple[bool, set[str]]:
    """Return ``(enabled, excluded_instance_names)`` from a floorplan JSON file.

    Native iFP bondpad placement is active only when ``io_placer.mode == "io_cell"``
    AND ``io_placer.io_cell.bond_pad.enable is True``. Inactive exclusions are
    ignored. When *strict* is True, unreadable/malformed floorplan files or invalid
    ``bond_pad`` field types raise ``ValueError`` instead of silently disabling.
    """
    if floorplan_path is None or not floorplan_path.is_file():
        return False, set()
    try:
        payload = json.loads(floorplan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"Unreadable floorplan config {floorplan_path}: {exc}") from exc
        return False, set()
    if not isinstance(payload, dict):
        if strict:
            raise ValueError(f"Floorplan config must be a JSON object: {floorplan_path}")
        return False, set()

    io_placer = payload.get("io_placer")
    if io_placer is None:
        return False, set()
    if not isinstance(io_placer, dict):
        if strict:
            raise ValueError(f"floorplan io_placer must be an object: {floorplan_path}")
        return False, set()
    if io_placer.get("mode") != "io_cell":
        return False, set()

    io_cell = io_placer.get("io_cell")
    if io_cell is None:
        return False, set()
    if not isinstance(io_cell, dict):
        if strict:
            raise ValueError(f"floorplan io_placer.io_cell must be an object: {floorplan_path}")
        return False, set()

    if "bond_pad" not in io_cell or io_cell["bond_pad"] is None:
        return False, set()
    bond_pad = io_cell["bond_pad"]
    if not isinstance(bond_pad, dict):
        if strict:
            raise ValueError(
                f"floorplan io_placer.io_cell.bond_pad must be an object: {floorplan_path}"
            )
        return False, set()

    raw_enable = bond_pad.get("enable", False)
    if not isinstance(raw_enable, bool):
        if strict:
            raise ValueError(
                f"floorplan io_placer.io_cell.bond_pad.enable must be a bool: {floorplan_path}"
            )
        return False, set()
    if not raw_enable:
        return False, set()

    raw_exclude = bond_pad.get("exclude_instances", [])
    if not isinstance(raw_exclude, list) or any(
        not isinstance(item, str) or not item for item in raw_exclude
    ):
        if strict:
            raise ValueError(
                "floorplan io_placer.io_cell.bond_pad.exclude_instances must be a list of "
                f"non-empty strings: {floorplan_path}"
            )
        raw_exclude = (
            [item for item in raw_exclude if isinstance(item, str) and item]
            if isinstance(raw_exclude, list)
            else []
        )
    return True, set(raw_exclude)


def workspace_floorplan_config_path(workspace: "Workspace") -> Path | None:
    """Resolve the workspace's ``floorplan_ecc.json`` path if configured or present."""
    if workspace.config and workspace.config.get(StepEnum.FLOORPLAN.value):
        return Path(workspace.config[StepEnum.FLOORPLAN.value])
    if workspace.directory:
        candidate = Path(workspace.directory) / "config" / "floorplan_ecc.json"
        if candidate.is_file():
            return candidate
    return None


def resolve_io_cell_definition(
    workspace: "Workspace",
    floorplan_path: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve the effective IO cell definition (external file overrides inline ``definition``)."""
    fp_path = floorplan_path or workspace_floorplan_config_path(workspace)
    if fp_path is None or not fp_path.is_file():
        return None
    try:
        payload = json.loads(fp_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    io_cell = (payload.get("io_placer") or {}).get("io_cell") if isinstance(payload, dict) else None
    if not isinstance(io_cell, dict):
        return None

    def_path = resolve_io_cell_definition_path(workspace, fp_path)
    if def_path is not None and def_path.is_file():
        try:
            file_payload = json.loads(def_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable IO cell definition {def_path}: {exc}") from exc
        if not isinstance(file_payload, dict):
            raise ValueError(f"IO cell definition must be a JSON object: {def_path}")
        return file_payload or None

    raw_def_path = io_cell.get("definition_file_path")
    if isinstance(raw_def_path, str) and raw_def_path:
        return None

    inline_def = io_cell.get("definition")
    if isinstance(inline_def, Mapping) and inline_def:
        return deepcopy(dict(inline_def))
    return None


def resolve_io_cell_definition_path(
    workspace: "Workspace",
    floorplan_path: Path | None = None,
) -> Path | None:
    """Resolve ``io_placer.io_cell.definition_file_path`` from the workspace floorplan config."""
    fp_path = floorplan_path or workspace_floorplan_config_path(workspace)
    if fp_path is None or not fp_path.is_file():
        return None
    try:
        payload = json.loads(fp_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    io_cell = (payload.get("io_placer") or {}).get("io_cell") if isinstance(payload, dict) else None
    raw_def = io_cell.get("definition_file_path") if isinstance(io_cell, dict) else None
    if not isinstance(raw_def, str) or not raw_def:
        return None
    candidate = Path(raw_def)
    if not candidate.is_absolute():
        candidate = fp_path.parent / candidate
    return candidate if candidate.is_file() else None


def _override_str_list(overrides: object, *keys: str) -> list[str] | None:
    cur = overrides
    for key in keys:
        if not isinstance(cur, Mapping) or key not in cur:
            return None
        cur = cur[key]
    if isinstance(cur, list) and all(isinstance(item, str) for item in cur):
        return list(cur)
    return None


def _append_unique_path(paths: list[str], target: Path) -> bool:
    resolved = target.resolve()
    if any(Path(item).resolve() == resolved for item in paths if item):
        return False
    paths.append(str(target))
    return True


def _remove_resolved_path(paths: list[str], resolved_target: str) -> list[str]:
    return [item for item in paths if not item or str(Path(item).resolve()) != resolved_target]


def sync_bondpad_libraries(workspace: "Workspace", *, write_sdc: bool = False) -> None:
    """Derive DB and PlaceOpt LEF lists cleanly for native bondpad placement.

    Preserves explicit ``config_overrides`` LEF lists and explicit user-supplied
    bondpad LEFs, appends ``pdk.bondpad_lef`` idempotently when native placement
    is active, and removes only previously auto-injected bondpad LEFs when native
    placement is turned off or switched away from ``io_cell`` mode.
    """
    fp_path = workspace_floorplan_config_path(workspace)
    native_enabled, _ = read_native_bondpad_settings(fp_path, strict=False)
    overrides = workspace.parameters.data.get("config_overrides", {})
    db_override_lefs = _override_str_list(overrides, "db", "INPUT", "lef_paths")
    dp_override_lefs = _override_str_list(overrides, "placeopt", "lef_input")

    prev_auto = recorded_auto_bondpad_lef(workspace.directory)
    base_lefs = [str(path) for path in workspace.pdk.lefs]
    if prev_auto:
        base_lefs = _remove_resolved_path(base_lefs, prev_auto)
        workspace.pdk.lefs = [Path(item) for item in base_lefs]

    bondpad_lef = Path(workspace.pdk.bondpad_lef) if workspace.pdk.bondpad_lef else None
    has_bondpad_lef = bondpad_lef is not None and bondpad_lef.is_file()

    db_lefs = list(db_override_lefs) if db_override_lefs is not None else list(base_lefs)
    auto_injected: str | None = None
    if (
        native_enabled
        and has_bondpad_lef
        and bondpad_lef is not None
        and _append_unique_path(db_lefs, bondpad_lef)
        and db_override_lefs is None
    ):
        auto_injected = str(bondpad_lef.resolve())

    db_path = workspace.config.get("db")
    if db_path:
        db_cfg = json_read(db_path)
        if not isinstance(db_cfg, dict) or "INPUT" not in db_cfg:
            raise OSError(f"DB config missing or corrupt: {db_path}")
        db_cfg["INPUT"]["lef_paths"] = db_lefs
        if write_sdc:
            db_cfg["INPUT"]["sdc_path"] = str(workspace.pdk.sdc or "")
        if not json_write(db_path, db_cfg):
            raise OSError(f"Failed to write DB config: {db_path}")

    dp_path = workspace.config.get("placeopt")
    if dp_path and Path(dp_path).is_file():
        dp_cfg = json_read(dp_path)
        if isinstance(dp_cfg, dict):
            dp_lefs = (
                list(dp_override_lefs)
                if dp_override_lefs is not None
                else [str(path) for path in [workspace.pdk.tech, *base_lefs] if path]
            )
            if native_enabled and has_bondpad_lef and bondpad_lef is not None:
                _append_unique_path(dp_lefs, bondpad_lef)
            dp_cfg["lef_input"] = dp_lefs
            if not json_write(dp_path, dp_cfg):
                raise OSError(f"Failed to write PlaceOpt config: {dp_path}")

    set_recorded_auto_bondpad_lef(workspace.directory, auto_injected)
