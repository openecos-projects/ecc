"""Resolve a PDK by name, root, external config and overrides."""

import json
from dataclasses import fields, replace
from pathlib import Path

from chipcompiler.utility.path import optional_path

from .builtins import PDK_ICS55, PDK_SG13G2
from .model import DEFAULT_ABC_LOAD, PDK, VIEW_FIELDS, apply_pdk_overrides
from .signoff import external_signoff_fields


def PDK_EXTERNAL(pdk_config: str | Path, pdk_name: str = "") -> PDK:
    data = _read_external_pdk_config(pdk_config)
    return _pdk_from_external_config(data, pdk_name)


def _read_external_pdk_config(pdk_config: str | Path) -> dict:
    with open(pdk_config, encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("external PDK JSON must be an object")
    return data


def _pdk_from_external_config(data: dict, pdk_name: str = "") -> PDK:
    requested_name = (pdk_name or "").strip()
    config_name = str(data.get("name", "")).strip()
    if requested_name and config_name and requested_name.lower() != config_name.lower():
        raise ValueError(
            f"PDK name mismatch: command line pdk={requested_name}, pdk_json.name={config_name}"
        )

    return PDK(
        name=config_name or requested_name,
        version=str(data.get("version", "")),
        root=optional_path(str(data.get("root", ""))),
        tech=optional_path(str(data.get("tech", ""))),
        lefs=data.get("lefs", []),
        libs=data.get("libs", []),
        mapping_file=optional_path(str(data.get("mapping_file", ""))),
        gds=data.get("gds", []),
        corners=data.get("corners", []),
        sdc=optional_path(str(data.get("sdc", ""))),
        spef=optional_path(str(data.get("spef", ""))),
        site_core=str(data.get("site_core", "")),
        site_io=str(data.get("site_io", "")),
        site_corner=str(data.get("site_corner", "")),
        tap_cell=str(data.get("tap_cell", "")),
        end_cap=str(data.get("end_cap", "")),
        buffers=data.get("buffers", []),
        fillers=data.get("fillers", []),
        tie_high_cell=str(data.get("tie_high_cell", "")),
        tie_low_cell=str(data.get("tie_low_cell", "")),
        dont_use=data.get("dont_use", []),
        abc_driver_cell=str(data.get("abc_driver_cell", "")),
        abc_load=float(data.get("abc_load", DEFAULT_ABC_LOAD)),
        sdc_load=float(data.get("sdc_load", 0.0)),
        buffer_drive_strengths={
            str(master): float(strength)
            for master, strength in dict(data.get("buffer_drive_strengths", {})).items()
        },
        latch_cells=data.get("latch_cells", {}),
        latch_pins=data.get("latch_pins", {}),
        inverter_cell=str(data.get("inverter_cell", "")),
        tbuf_cell=str(data.get("tbuf_cell", "")),
        tbuf_pins=data.get("tbuf_pins", {}),
        **external_signoff_fields(data),
    )


#: PDKs with a built-in profile. The CLI accepts these names; ``_builtin_pdk``
#: resolves one of them to its profile.
BUILTIN_PDK_NAMES = frozenset({"ics55", "sg13g2"})


def _builtin_pdk(pdk_name: str, pdk_root: str | Path = "") -> PDK | None:
    if pdk_name == "ics55":
        return PDK_ICS55(pdk_root=pdk_root)
    if pdk_name == "sg13g2":
        return PDK_SG13G2(pdk_root=pdk_root)
    return None


def _merge_builtin_pdk_with_external_config(
    builtin: PDK,
    external: PDK,
    data: dict,
) -> PDK:
    """Overlay only explicitly configured external fields on a built-in PDK."""
    configured = {field.name for field in fields(PDK)} & set(data)
    configured -= {"name", "root"}
    if builtin.name == "ics55":
        # A package identifier must not replace the built-in tool configuration key.
        configured.discard("version")
    result = replace(builtin, **{field: getattr(external, field) for field in configured})
    result._configured_views = VIEW_FIELDS & configured
    return result


def get_pdk(
    pdk_name: str,
    pdk_root: str | Path = "",
    pdk_config: str | Path = "",
    overrides: dict | None = None,
    *,
    validate: bool = True,
) -> PDK:
    """
    Return the PDK instance based on the given pdk name.
    """
    pdk_name_normalized = (pdk_name or "").strip().lower()
    if pdk_config:
        external_data = _read_external_pdk_config(pdk_config)
        external_pdk = _pdk_from_external_config(
            data=external_data,
            pdk_name=pdk_name_normalized,
        )
        builtin = _builtin_pdk(
            external_pdk.name.lower(),
            pdk_root=external_pdk.root or pdk_root,
        )
        pdk = (
            _merge_builtin_pdk_with_external_config(builtin, external_pdk, external_data)
            if builtin is not None
            else external_pdk
        )
    else:
        # A PDK with no built-in entry is still rooted somewhere. Keep that root
        # so its own `ecc-configs/` tool overrides and PDK-relative content paths
        # resolve the way a built-in PDK's do. Only the root the caller resolved
        # is used; ECC_PDK_ROOT is read at the CLI boundary, not here.
        external_root = str(pdk_root).strip()
        pdk = _builtin_pdk(pdk_name_normalized, pdk_root=pdk_root) or PDK(
            name=pdk_name_normalized,
            root=Path(external_root).expanduser().resolve() if external_root else None,
        )
    overrides = overrides or {}
    pdk = apply_pdk_overrides(pdk, overrides)
    if validate:
        pdk.validate(overrides)
    return pdk
