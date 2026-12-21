"""Resolve native RCX process inputs without conflating RC and GDS layer maps."""

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.parameter import update_parameters
from chipcompiler.utility import JsonReadError, json_read_strict, json_write

from .tool_configs import tool_config

if TYPE_CHECKING:
    from . import Workspace

# SHA-256 of the retired ECC-bundled ICS55 v2 identity map previously copied to
# <workspace>/config/rcx_layers.map; user-edited copies are preserved.
_LEGACY_ICS55_V2_BUNDLED_MAP_SHA256 = (
    "89921785addce5c7010d1866d921f930fb1bd6359a56856663fefcec7f6a6a50"
)
_LEGACY_ICS55_V2_CORNERS = {
    "TYPICAL": "TYP",
    "RCbest": "RCbest",
    "RCworst": "RCworst",
    "Cbest": "Cbest",
    "Cworst": "Cworst",
}


def _is_legacy_generated_map(path: Path) -> bool:
    if not path.is_file():
        return True
    return hashlib.sha256(path.read_bytes()).hexdigest() == _LEGACY_ICS55_V2_BUNDLED_MAP_SHA256


def _migrate_legacy_ics55_v2_inputs(
    config: dict, profile: dict, config_path: Path, pdk_root: Path | None
) -> None:
    profile_map = profile.get("mapping_file", "")
    workspace_map = config_path.with_name("rcx_layers.map")
    current_map = config.get("mapping_file", "")
    if profile_map and (
        current_map == ""
        or (current_map == str(workspace_map) and _is_legacy_generated_map(workspace_map))
    ):
        config["mapping_file"] = profile_map

    profile_corners = {
        corner["name"]: corner
        for corner in profile.get("corners", [])
        if isinstance(corner, dict) and corner.get("name")
    }
    for corner in config.get("corners", []):
        if not isinstance(corner, dict):
            continue
        name = corner.get("name")
        if not isinstance(name, str):
            continue
        suffix = _LEGACY_ICS55_V2_CORNERS.get(name)
        target = profile_corners.get(name)
        if not suffix or not target:
            continue
        for key, legacy_rel in (
            ("process_file", f"techfile/ICsprout55_{suffix}.tech"),
            ("captab_file", f"techfile/ICsprout55_{suffix}.captab"),
        ):
            candidates = {legacy_rel}
            if pdk_root is not None:
                candidates.add(str(pdk_root / legacy_rel))
            if corner.get(key) in candidates and target.get(key):
                corner[key] = target[key]


def refresh_rcx_config(workspace: "Workspace") -> None:
    config_path = workspace.config["rcx"]
    current = json_read_strict(config_path)
    if not isinstance(current, dict):
        raise JsonReadError(f"RCX config must be an object: {config_path}")
    configs_dir = Path(__file__).resolve().parents[2] / "tools" / "ecc" / "configs"
    profile = tool_config(configs_dir, config_path.name, workspace.pdk)
    # Existing configs from the former built-in backend lack process inputs.
    # Fill absent keys from the PDK profile, preserving explicit overrides.
    config = update_parameters(current, deepcopy(profile))

    if workspace.pdk.config_variant == "ics55-v2":
        _migrate_legacy_ics55_v2_inputs(config, profile, config_path, workspace.pdk.root)

    def resolve_path(record: dict, key: str) -> None:
        if not record.get(key):
            return
        path = Path(record[key])
        if not path.is_absolute():
            if workspace.pdk.root is None:
                raise ValueError(f"RCX {key} needs a PDK root: {path}")
            path = workspace.pdk.root / path
        record[key] = str(path)

    resolve_path(config, "mapping_file")
    for corner in config.get("corners", []):
        if isinstance(corner, dict):
            for key in ("process_file", "captab_file"):
                resolve_path(corner, key)
    if not json_write(config_path, config):
        raise OSError(f"Failed to write RCX config: {config_path}")
