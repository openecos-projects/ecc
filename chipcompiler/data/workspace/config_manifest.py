#!/usr/bin/env python

"""Last-derived-state record for the generated ``config/*.json`` files.

``refresh_workspace_config`` regenerates the parameter/PDK-derived fields
of the managed workspace configs. ``ecc workspace refresh`` overwrites those
files wholesale from ``ecc.toml``; comparing the on-disk content against
this record distinguishes a file touched since the last derivation (a hand
edit, or any write outside the derivation path) from an untouched tree, so
refresh can refuse to clobber edits instead of silently discarding them.
"""

from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.config_params.floorplan import pdn_defaults
from chipcompiler.utility import file_digest, json_read, json_read_object, json_write

if TYPE_CHECKING:
    from .models import Workspace

DERIVED_CONFIG_MANIFEST_FILENAME = "config-derived-manifest.json"


def derived_config_manifest_path(workspace_dir: str | Path) -> Path:
    return Path(workspace_dir) / "home" / DERIVED_CONFIG_MANIFEST_FILENAME


def record_derived_config(workspace: "Workspace") -> bool:
    """Write the hash manifest of the managed config files after a derivation.

    Called at the end of ``refresh_workspace_config`` (atomic tmp+replace,
    the same transaction style as the other ``home/`` JSON state), so the
    record always describes exactly what the derivation produced.
    """
    from .paths import _WORKSPACE_CONFIG_FILENAMES

    if not workspace.config:
        return False
    config_dir_value = workspace.config.get("dir")
    if config_dir_value is None:
        return False
    config_dir = Path(config_dir_value)
    if not config_dir.is_dir():
        return False
    files = {}
    for filename in sorted(set(_WORKSPACE_CONFIG_FILENAMES.values())):
        digest = file_digest(config_dir / filename)
        if digest is not None:
            files[filename] = {"sha256": digest[0], "size": digest[1]}
    manifest_path = derived_config_manifest_path(workspace.directory)
    # init_workspace_config runs before home/ exists (create_workspace makes
    # it later), so the atomic json_write needs the parent prepared.
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    existing = json_read(manifest_path) if manifest_path.is_file() else {}
    payload: dict[str, object] = {"files": files}
    # A preserved edit will match the new hash too. Only non-default mesh
    # lists left without a parameter owner need protection on the next refresh.
    if "floorplan_ecc.json" in files:
        pdn = json_read_object(config_dir / "floorplan_ecc.json").get_obj("pdn_generator")
        overrides = workspace.parameters.data.get("config_overrides", {})
        explicit = overrides.get("floorplan", {}).get("pdn_generator", {})
        core = pdn_defaults(workspace.pdk, "auto")
        chip = pdn_defaults(workspace.pdk, "io_cell")
        edited = [
            key
            for key in core
            if key not in explicit and key in pdn and pdn[key] not in (core[key], chip[key])
        ]
        if edited:
            payload["hand_edited_pdn_mesh"] = edited
    if isinstance(existing, dict) and isinstance(existing.get("auto_bondpad_lef"), str):
        payload["auto_bondpad_lef"] = existing["auto_bondpad_lef"]
    return json_write(manifest_path, payload)


def recorded_auto_bondpad_lef(workspace_dir: str | Path | None) -> str | None:
    """Return the resolved bondpad LEF path previously auto-injected by ECC, if any."""
    if not workspace_dir:
        return None
    manifest_path = derived_config_manifest_path(workspace_dir)
    if not manifest_path.is_file():
        return None
    manifest = json_read(manifest_path)
    value = manifest.get("auto_bondpad_lef") if isinstance(manifest, dict) else None
    return value if isinstance(value, str) and value else None


def set_recorded_auto_bondpad_lef(
    workspace_dir: str | Path | None, resolved_lef: str | None
) -> bool:
    """Persist or clear the auto-injected bondpad LEF marker in the derived manifest."""
    if not workspace_dir:
        return True
    manifest_path = derived_config_manifest_path(workspace_dir)
    existing = json_read(manifest_path) if manifest_path.is_file() else {}
    payload = dict(existing) if isinstance(existing, dict) else {}
    if resolved_lef:
        payload["auto_bondpad_lef"] = resolved_lef
    else:
        payload.pop("auto_bondpad_lef", None)
    if not payload and not manifest_path.is_file():
        return True
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    return json_write(manifest_path, payload)


def modified_derived_configs(workspace_dir: str | Path) -> list[str]:
    """Managed config files whose content differs from the last derivation.

    An absent or empty record (first refresh, or a workspace predating the
    record) means there is nothing to compare against: refresh proceeds.
    """
    manifest = json_read(derived_config_manifest_path(workspace_dir))
    recorded = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(recorded, dict) or not recorded:
        return []
    config_dir = Path(workspace_dir) / "config"
    modified = []
    for filename in sorted(recorded):
        digest = file_digest(config_dir / filename)
        current = {"sha256": digest[0], "size": digest[1]} if digest is not None else None
        if current != recorded[filename]:
            modified.append(filename)
    return modified


def unmodified_derived_configs(workspace_dir: str | Path) -> frozenset[str]:
    """Managed config filenames whose on-disk bytes match the recorded baseline."""
    manifest = json_read(derived_config_manifest_path(workspace_dir))
    recorded = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(recorded, dict) or not recorded:
        return frozenset()
    modified = set(modified_derived_configs(workspace_dir))
    return frozenset(name for name in recorded if isinstance(name, str) and name not in modified)


def refresh_relocated_derived_configs(
    workspace_dir: str | Path,
    unmodified: frozenset[str],
    relocated_paths: Collection[Path],
) -> bool:
    """Update baseline hashes only for clean managed configs rewritten by relocation."""
    if not unmodified or not relocated_paths:
        return True
    manifest_path = derived_config_manifest_path(workspace_dir)
    manifest = json_read(manifest_path)
    recorded = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(recorded, dict) or not recorded:
        return True
    relocated = set(relocated_paths)
    config_dir = Path(workspace_dir) / "config"
    updated = dict(recorded)
    changed = False
    for filename in sorted(unmodified):
        if filename not in updated or Path("config") / filename not in relocated:
            continue
        digest = file_digest(config_dir / filename)
        if digest is None:
            continue
        entry = {"sha256": digest[0], "size": digest[1]}
        if updated[filename] != entry:
            updated[filename] = entry
            changed = True
    if not changed:
        return True
    return json_write(manifest_path, {**manifest, "files": updated})
