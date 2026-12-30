"""Persist realized layout dimensions after a physical step."""

from copy import deepcopy
from dataclasses import replace

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read


def persist_layout_parameters(workspace: Workspace, step: EccStep, db_json: dict) -> bool:
    from chipcompiler.data.parameter import save_parameter, update_parameters

    if db_json:
        die_bounding_width = db_json.get("Design Layout", {}).get("die_bounding_width", 0)
        die_bounding_height = db_json.get("Design Layout", {}).get("die_bounding_height", 0)
        die_area = db_json.get("Design Layout", {}).get("die_area", 0)

        core_bounding_width = db_json.get("Design Layout", {}).get("core_bounding_width", 0)
        core_bounding_height = db_json.get("Design Layout", {}).get("core_bounding_height", 0)
        core_area = db_json.get("Design Layout", {}).get("core_area", 0)

        margin = workspace.parameters.data.get("core", {}).get("margin", [0, 0])

        # Preserve the requested aspect ratio: site-aligned geometry is an
        # output, not a new input for the next floorplan stage.
        update_param = {
            "core": {
                "size": [core_bounding_width, core_bounding_height],
                "area": core_area,
                "bounding_box": (
                    f"({margin[0]} , {margin[1]}) "
                    f"({core_bounding_width + margin[0]} , {core_bounding_height + margin[1]})"
                ),
            },
        }
        # In die_util mode the realized die dimensions are outputs of the
        # geometry solver, not inputs: re-pinning "[params.die] size" would
        # make every later config refresh force die_size and invalidate the
        # utilization the floorplan just consumed. Only die_size workspaces
        # keep the explicit-size pin.
        floorplan_mode = None
        try:
            floorplan_config = json_read(workspace.config[StepEnum.FLOORPLAN.value])
            floorplan_mode = (floorplan_config.get("die_builder") or {}).get("mode")
        except (OSError, ValueError, KeyError):
            floorplan_mode = None
        if floorplan_mode != "die_util":
            update_param = {
                "die": {"size": [die_bounding_width, die_bounding_height], "area": die_area},
                **update_param,
            }

        parameters = replace(workspace.parameters, data=deepcopy(workspace.parameters.data))
        update_parameters(parameters_src=update_param, parameters_target=parameters.data)
        if parameters.path is not None and not save_parameter(parameters):
            workspace.logger.error("Failed to persist updated parameters after %s", step.name)
            return False
        workspace.parameters.data = parameters.data
    return True
