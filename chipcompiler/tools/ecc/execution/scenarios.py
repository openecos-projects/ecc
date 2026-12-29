#!/usr/bin/env python
import os
from pathlib import Path

from chipcompiler.data.artifacts.names import temperature_token
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.data.handshake.messages import ParasiticsSource
from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.storage.artifacts.readiness import parasitics_source
from chipcompiler.tools.ecc.spef_io import resolve_corner_spef
from chipcompiler.utility import json_read


def _workspace_sta_config_path(workspace: Workspace) -> str | None:
    config_path = workspace_config_key_path(workspace.directory, StepEnum.STA.value)
    return os.fspath(config_path) if config_path is not None else None


def has_parasitics(workspace: Workspace, step: EccStep) -> bool:
    """Whether *step* has parasitics to read; see :func:`parasitics_source`."""
    return _parasitics_source(workspace, step) is not None


def _parasitics_source(workspace: Workspace, step: EccStep) -> ParasiticsSource | None:
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    return parasitics_source(
        load_request(Path(step.directory)),
        declared_spef=getattr(getattr(workspace, "pdk", None), "spef", None),
    )


def collect_sta_signoff_items(workspace: Workspace, step: EccStep) -> list[dict]:
    sta_config = _workspace_sta_config_path(workspace)
    if sta_config is None:
        return []
    sta_data = json_read(sta_config)
    source = _parasitics_source(workspace, step)
    if source is None:
        raise ValueError(
            f"{step.name} has no parasitics: no successful upstream RCX run, no inherited RCX "
            "outputs and no declared design.spef"
        )
    declared_spef = getattr(getattr(workspace, "pdk", None), "spef", None)

    spef_design_name = workspace.design.top_module or workspace.design.name
    items = []

    for signoff_group in sta_data.get("signoff", []):
        for corner_name, rcx_corner_names in signoff_group.items():
            for rcx_corner_name in rcx_corner_names:
                liberty = select_liberty_group(
                    sta_data.get("liberty", []), corner_name, rcx_corner_name
                )
                if liberty is None:
                    workspace.logger.error(
                        "No Liberty group for %s/%s in %s", corner_name, rcx_corner_name, sta_config
                    )
                    return []
                temperature = liberty["temperature"]
                liberty_files = liberty["path"]
                require_installed_liberty([*liberty_files, *liberty.get("min_path", [])])
                spef_file = (
                    str(declared_spef)
                    if source.rcx_output_dir is None
                    else str(
                        resolve_corner_spef(
                            source.rcx_output_dir,
                            spef_design_name,
                            rcx_corner_name,
                            temperature_token(temperature),
                            accepted=source.accepted,
                        )
                    )
                )
                items.append(
                    {
                        "corner": corner_name,
                        "temperature": temperature,
                        "rcx_corner": rcx_corner_name,
                        "liberty_files": liberty_files,
                        "min_liberty_files": liberty.get("min_path", []),
                        "spef_file": spef_file,
                    }
                )

    return items


def typical_signoff_item(signoff_items: list[dict]) -> dict | None:
    return next(
        (
            item
            for item in signoff_items
            if item.get("corner") == "TYP" and item.get("rcx_corner") == "TYPICAL"
        ),
        None,
    )
