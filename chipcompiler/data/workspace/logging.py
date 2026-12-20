"""Workspace and step log projections."""

from dataclasses import fields, is_dataclass
from typing import Any

from chipcompiler.utility import Logger, dict_to_str

from .layout import EccData
from .models import Workspace, WorkspaceStep


def step_group_to_dict(group: Any) -> dict:
    """Project a typed path group to its flat dictionary for logging.

    Reproduces the established per-builder key set: a scalar/path field is
    emitted only when populated (so a variant's inherited-but-unset fields — e.g.
    ``db`` on a synthesis output, or ``sizer_env`` on a non-sizer script — do not
    appear), while list/mapping payloads (``spef``/``steps``/``checklist``) are
    always emitted as the builders always initialized them. Renames ``def_`` to
    ``"def"``, flattens ``EccData.steps`` into its dynamic per-step keys, and
    recurses into nested groups (e.g. ``report.sta``).
    """
    result: dict = {}
    for f in fields(group):
        if f.name == "steps" and isinstance(group, EccData):
            result.update(group.steps)
            continue
        if f.name == "requires_slang":
            # typed-model gate flag, not a legacy path key; never projected.
            continue
        value = getattr(group, f.name)
        if is_dataclass(value) and not isinstance(value, type):
            value = step_group_to_dict(value)
        elif value is None:
            # A field this builder never populated (inherited from the base or a
            # sibling variant); it was not in the legacy dict, so skip it.
            continue
        key = "def" if f.name == "def_" else f.name
        result[key] = value
    return result


def log_workspace_step(step: WorkspaceStep, logger: Logger):
    logger.log_section(f"step {step.name} info")
    logger.info(f"step name         : {step.name}")
    logger.info(f"step eda          : {step.tool}")
    logger.info(f"step eda version  : {step.version}")
    logger.info(f"step subworkspace : {step.directory}")

    logger.info("\ninput - \n%s", dict_to_str(step_group_to_dict(step.input)))
    logger.info("\noutput - \n%s", dict_to_str(step_group_to_dict(step.output)))
    logger.info("\ndata - \n%s", dict_to_str(step_group_to_dict(step.data)))
    logger.info("\nfeature - \n%s", dict_to_str(step_group_to_dict(step.feature)))
    logger.info("\nreport - \n%s", dict_to_str(step_group_to_dict(step.report)))
    logger.info("\nlog - \n%s", dict_to_str(step_group_to_dict(step.log)))
    logger.info("\nscript - \n%s", dict_to_str(step_group_to_dict(step.script)))
    logger.info("\nanalysis - \n%s", dict_to_str(step_group_to_dict(step.analysis)))
    logger.info("\nsubflow - \n%s", dict_to_str(step_group_to_dict(step.subflow)))
    logger.info("\nchecklist - \n%s", dict_to_str(step_group_to_dict(step.checklist)))
    logger.log_separator()


def log_workspace(workspace: Workspace):
    workspace.logger.log_section("workspace info")
    workspace.logger.info("workspace      : %s", workspace.directory)
    workspace.logger.info("config         : %s", workspace.config.get("dir", ""))
    workspace.logger.info("PDK            : %s", workspace.pdk.name)
    workspace.logger.info("design         : %s", workspace.design.name)
    workspace.logger.info("top module     : %s", workspace.design.top_module)
    workspace.logger.info("origin def     : %s", workspace.design.origin_def)
    workspace.logger.info("origin verilog : %s", workspace.design.origin_verilog)
    workspace.logger.info("golden verilog : %s", workspace.design.golden_verilog)
    workspace.logger.info("input filelist : %s", workspace.design.input_filelist)
    workspace.logger.info("sdc            : %s", workspace.pdk.sdc)
    workspace.logger.info("spef           : %s", workspace.pdk.spef)


def log_parameters(workspace: Workspace):
    workspace.logger.log_section("parameters info")
    workspace.logger.info("parameters     : %s", workspace.parameters.path)
    workspace.logger.info("\n%s", dict_to_str(workspace.parameters.data))


def log_flow(workspace: Workspace):
    def format_string(text: str, len=20) -> str:
        return text.ljust(len, " ")

    workspace.logger.log_section("flow info")
    workspace.logger.info("flow           : %s", workspace.flow.path)
    workspace.logger.info(
        "%s | %s | %s | %s",
        format_string("name"),
        format_string("tool"),
        format_string("state"),
        format_string("runtime"),
    )
    for step in workspace.flow.data.get("steps", []):
        workspace.logger.info(
            "%s | %s | %s | %s",
            format_string(step.get("name", "")),
            format_string(step.get("tool", "")),
            format_string(step.get("state", "")),
            format_string(step.get("runtime", "")),
        )
