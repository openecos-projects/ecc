"""Workspace and step configuration paths."""

from pathlib import Path
from typing import Final

from ..tool.config_reads import step_config_keys
from ..types import StepBaseEnum, StepEnum
from .models import Workspace

_WORKSPACE_CONFIG_FILENAMES: Final[dict[str, str]] = {
    "db": "db_ecc.json",
    StepEnum.CTS.value: "cts_ecc.json",
    StepEnum.DRC.value: "drc_ecc.json",
    StepEnum.FLOORPLAN.value: "floorplan_ecc.json",
    "macro_location": "macro_location.tcl",
    StepEnum.ROUTING.value: "routing_ecc.json",
    StepEnum.FILLER.value: "filler_ecc.json",
    StepEnum.RCX.value: "rcx_ecc.json",
    StepEnum.STA.value: "sta_ecc.json",
    "optimization": "optimization.json",
    StepEnum.EMIR.value: "emir_ecc.json",
    "placeopt": "placement.json",
}

_LEGACY_CONFIG_FILENAMES: Final[dict[str, str]] = {
    "dreamplace": "dreamplace_ecc.json",
    "sizer": "sizer_ecc.json",
}


def workspace_config_paths(workspace_dir: str | Path) -> dict[str, Path]:
    config_dir = Path(workspace_dir) / "config"
    return {
        "dir": config_dir,
        **{
            config_key: config_dir / filename
            for config_key, filename in _WORKSPACE_CONFIG_FILENAMES.items()
        },
    }


def workspace_config_key_path(workspace_dir: str | Path, config_key: str) -> Path | None:
    paths = workspace_config_paths(workspace_dir)
    if config_key in paths:
        return paths[config_key]
    legacy = _LEGACY_CONFIG_FILENAMES.get(config_key)
    if legacy is not None:
        return paths["dir"] / legacy
    return None


def step_config_paths(
    workspace_dir: str | Path,
    step: str | StepBaseEnum,
    tool: str | None,
    *,
    existing_only: bool = False,
) -> tuple[Path, ...]:
    paths = workspace_config_paths(workspace_dir)
    result = []
    for config_key in step_config_keys(step, tool):
        path = paths.get(config_key)
        if path is None:
            continue
        if existing_only and not path.is_file():
            continue
        result.append(path)
    return tuple(result)


def build_workspace_config_paths(workspace: Workspace) -> dict[str, Path]:
    """Build workspace-level config file paths."""
    return workspace_config_paths(workspace.directory)
