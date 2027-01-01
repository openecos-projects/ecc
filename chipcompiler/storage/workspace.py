"""Create, reopen and reset persisted workspaces."""

from pathlib import Path
from typing import TYPE_CHECKING, Any

from chipcompiler.utility import Logger, create_logger
from chipcompiler.utility.filelist import MaterializedFilelist
from chipcompiler.utility.path import path_text

if TYPE_CHECKING:
    from chipcompiler.data.parameter import Parameters
    from chipcompiler.data.pdk import PDK
    from chipcompiler.data.workspace.models import Workspace


def _workspace_directory_has_existing_data(workspace_dir: Path) -> bool:
    if not workspace_dir.exists():
        return False
    if not workspace_dir.is_dir():
        return True

    try:
        next(workspace_dir.iterdir())
    except StopIteration:
        return False
    except OSError:
        return True
    return True


def create_workspace(
    directory: str | Path,
    origin_def: str | Path,
    origin_verilog: str | Path,
    pdk: "PDK | str",
    parameters: "Parameters | dict",
    input_filelist: str | Path = "",
    pdk_root: str | Path = "",
    pdk_json: str | Path = "",
    flow_config: dict | None = None,
    sdc: str | Path = "",
    spef: str | Path = "",
    golden_verilog: str | Path = "",
    pdk_overrides: dict | None = None,
    filelist_plan: "MaterializedFilelist | None" = None,
) -> "Workspace | None":
    """
    Create a workspace for chip design flow.

    Args:
        directory: Workspace directory path
        origin_def: Original DEF file path (for physical design)
        origin_verilog: Original verilog file path (RTL or synthesized netlist)
        pdk: PDK information (LEF, Liberty, SDC, etc.)
        parameters: Design parameters (clock, frequency, etc.)
        sdc: Optional five-field timing-input file copied into workspace/origin/
        spef: Optional extracted parasitics copied into workspace/origin/
        golden_verilog: Optional comparison netlist copied for an LEC entry step
        input_filelist: Optional filelist for synthesis (SystemVerilog sources)

    Returns:
        Workspace instance with all paths configured

    Note:
        - origin_verilog can be either RTL (requires SYNTHESIS step) or
          pre-synthesized netlist (skips SYNTHESIS)
        - input_filelist takes priority over origin_verilog for synthesis when both exist
        - All input files are copied to workspace/origin/ directory
    """
    # The skip policy, the LEC engine, the inserted steps, the selected range,
    # and the resulting ledger are fully resolved before anything on disk is
    # touched: invalid configuration (including a preset target whose endpoint the policy
    # skips) is an error, never a partial workspace.
    from chipcompiler.data.flow.build import build_dynamic_flow_data
    from chipcompiler.data.flow.insertion import resolve_insert_steps
    from chipcompiler.data.flow.selection import resolve_lec_engine, resolve_skip_steps
    from chipcompiler.data.parameter import (
        Parameters,
        get_parameters,
        save_parameter,
        update_parameters,
    )
    from chipcompiler.data.pdk import PDK, get_pdk
    from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS
    from chipcompiler.data.workspace.config import (
        workspace_config_path as workspace_config_toml_path,
    )
    from chipcompiler.data.workspace.logging import log_parameters, log_workspace
    from chipcompiler.data.workspace.models import Workspace
    from chipcompiler.data.workspace.paths import build_workspace_config_paths
    from chipcompiler.data.workspace.refresh import init_workspace_config

    resolve_skip_steps(flow_config)
    resolve_lec_engine(flow_config)
    resolve_insert_steps(flow_config)
    dynamic_flow_data = build_dynamic_flow_data(flow_config)

    # create workspace directory
    import shutil

    workspace_dir = Path(directory).expanduser().resolve()
    origin_dir = workspace_dir / "origin"
    home_dir = workspace_dir / "home"
    log_dir = workspace_dir / "log"
    if _workspace_directory_has_existing_data(workspace_dir):
        return None

    # create workspace instance
    workspace = Workspace(directory=workspace_dir)

    # pdk
    if isinstance(pdk, PDK):
        workspace.pdk = pdk

    if isinstance(pdk, str):
        workspace.pdk = get_pdk(
            pdk_name=pdk, pdk_root=pdk_root, pdk_config=pdk_json, overrides=pdk_overrides
        )

    explicit_sdc_path = Path(sdc).expanduser().resolve() if sdc else None
    if explicit_sdc_path is not None:
        workspace.pdk.sdc = explicit_sdc_path
    explicit_spef_path = Path(spef).expanduser().resolve() if spef else None
    if explicit_spef_path is not None:
        workspace.pdk.spef = explicit_spef_path

    # update config
    if isinstance(parameters, Parameters):
        workspace.design.name = parameters.data["design"]
        workspace.design.top_module = parameters.data["top_module"]
        workspace.parameters = parameters

    if isinstance(parameters, dict):
        # format parameters
        pdk_name = workspace.pdk.name or (pdk if isinstance(pdk, str) else "")
        workspace.parameters = get_parameters(pdk_name)
        update_parameters(parameters_src=parameters, parameters_target=workspace.parameters.data)

        workspace.design.name = workspace.parameters.data["design"]
        workspace.design.top_module = workspace.parameters.data["top_module"]

    from chipcompiler.data.workspace.inputs import origin_timing_parameters, persist_origin_inputs

    timing_parameters = origin_timing_parameters(workspace)
    try:
        workspace_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    # update path
    workspace.config = build_workspace_config_paths(workspace)

    # create logger first (needed for copy operations)
    log_dir.mkdir(parents=True, exist_ok=True)
    workspace.logger = create_logger(name=workspace.parameters.data["design"], log_dir=log_dir)

    # update origin files to workspace origin folder
    origin_dir.mkdir(parents=True, exist_ok=True)
    workspace.config["dir"].mkdir(parents=True, exist_ok=True)
    persist_origin_inputs(
        workspace,
        origin_dir,
        workspace_dir,
        origin_def=origin_def,
        origin_verilog=origin_verilog,
        input_filelist=input_filelist,
        golden_verilog=golden_verilog,
        timing_parameters=timing_parameters,
        filelist_plan=filelist_plan,
    )
    if workspace.design.input_filelist is not None:
        # The in-memory rebind dies with this process; persist the frozen copy
        # so reloaded workspaces (step subprocesses, later sessions) keep the
        # filelist input instead of falling back to the single origin verilog.
        workspace.parameters.data["file_list"] = str(
            workspace.design.input_filelist.relative_to(workspace_dir)
        )

    init_workspace_config(workspace)

    # set workspace state paths
    home_dir.mkdir(parents=True, exist_ok=True)
    workspace.flow.path = home_dir / "flow.json"
    workspace.parameters.path = workspace_config_toml_path(home_dir.parent)
    if dynamic_flow_data:
        from .ledger.writer import save_ledger

        workspace.flow.data = dynamic_flow_data
        from chipcompiler.data.flow.controls import project_flow_options

        project_flow_options(workspace)
        from chipcompiler.data.workspace.config import flow_section_from_flow_config

        flow_section = flow_section_from_flow_config(flow_config)
        if flow_section:
            workspace.parameters.data["_flow"] = flow_section

        steps = dynamic_flow_data.get("steps", [])
        if steps and workspace.design.golden_verilog is not None:
            steps[0].setdefault("info", {})["golden_verilog"] = str(workspace.design.golden_verilog)
        if steps and workspace.pdk.spef is not None:
            steps[0].setdefault("info", {})["spef"] = str(workspace.pdk.spef)
        if not save_ledger(workspace.flow):
            raise OSError(f"Failed to write initial flow.json: {workspace.flow.path}")
    elif isinstance(flow_config, dict) and any(key in flow_config for key in FLOW_POLICY_KEYS):
        # A policy-only flow config selects no steps (the preset or the
        # ledger-less rebuild owns the chain), but the declared policy must
        # still persist so later rebuilds resolve the same chain.
        from chipcompiler.data.workspace.config import validate_flow_config

        workspace.parameters.data["_flow"] = validate_flow_config(
            {key: flow_config[key] for key in FLOW_POLICY_KEYS if key in flow_config}
        )

    if workspace.pdk.root:
        workspace.parameters.data["pdk_root"] = str(workspace.pdk.root)
    if isinstance(pdk, str) and pdk_overrides:
        from copy import deepcopy

        persisted_overrides = deepcopy(pdk_overrides)
        for key in ("sdc", "spef"):
            if key in persisted_overrides:
                persisted_overrides[key] = path_text(getattr(workspace.pdk, key))
        workspace.parameters.data["pdk_overrides"] = persisted_overrides
    if pdk_json:
        pdk_config_path = home_dir / "pdk.json"
        shutil.copy(pdk_json, pdk_config_path)
        workspace.parameters.data["pdk_config"] = str(pdk_config_path)

    # save parameter
    if not save_parameter(workspace.parameters):
        raise OSError(f"Failed to save parameters: {workspace.parameters.path}")

    log_workspace(workspace)
    log_parameters(workspace)

    return workspace


def load_workspace(
    directory: str | Path, *, read_only: bool = False, defer_flow_options: bool = False
) -> Any:
    """Hydrate a workspace. Staged forks project options with their first valid ledger."""
    from chipcompiler.data.schema_versions import PARAMS_TOML, require_file_schema_version
    from chipcompiler.data.workspace.logging import log_parameters, log_workspace
    from chipcompiler.data.workspace.read import read_workspace

    from .ledger.options import sync_flow_options_projection

    workspace_dir = Path(directory).expanduser().resolve()
    home_dir = workspace_dir / "home"
    if not workspace_dir.exists():
        return None

    if not read_only:
        from chipcompiler.data.workspace.transaction import recover_workspace_file_transaction

        recover_workspace_file_transaction(workspace_dir)
        require_file_schema_version(PARAMS_TOML, workspace_dir)

    workspace = read_workspace(workspace_dir, read_only=read_only)
    if workspace is None:
        return None
    parameters = workspace.parameters

    if not defer_flow_options:
        sync_flow_options_projection(workspace, persist=not read_only)
    if read_only:
        workspace.logger = Logger(name=parameters.data["design"])
    else:
        home_dir.mkdir(parents=True, exist_ok=True)
        workspace.config["dir"].mkdir(parents=True, exist_ok=True)
        workspace.logger = create_logger(
            name=parameters.data["design"], log_dir=workspace_dir / "log"
        )
        log_workspace(workspace)
        log_parameters(workspace)

    return workspace


def _reset_workspace_checklist(workspace: "Workspace") -> None:
    from chipcompiler.data.checklist import Checklist, workspace_checklist_path

    checklist_path = workspace_checklist_path(workspace.directory)
    checklist = Checklist(checklist_path)
    checklist.data["checklist"] = []
    if not checklist.save():
        raise OSError(f"failed to reset workspace checklist: {checklist_path}")


def _reset_workspace_runtime_parameters(workspace: "Workspace") -> None:
    from copy import deepcopy

    from chipcompiler.data.parameter import get_parameters, save_parameter

    current_data = workspace.parameters.data or {}
    pdk_name = str(current_data.get("pdk", "")).lower()
    template_parameters = get_parameters(pdk_name)
    template_data = deepcopy(template_parameters.data)

    die_template = template_data.get("die")
    if isinstance(die_template, dict) and isinstance(current_data.get("die"), dict):
        current_data["die"] = deepcopy(die_template)

    core_template = template_data.get("core")
    if isinstance(core_template, dict) and isinstance(current_data.get("core"), dict):
        current_core = current_data["core"]
        current_data["core"] = {
            **deepcopy(core_template),
            "utilitization": current_core.get("utilitization", core_template.get("utilitization")),
            "margin": deepcopy(current_core.get("margin", core_template.get("margin"))),
            "aspect_ratio": current_core.get("aspect_ratio", core_template.get("aspect_ratio")),
        }

    if not save_parameter(workspace.parameters):
        import logging

        logging.getLogger(__name__).warning(
            "Failed to persist workspace parameters after template refresh"
        )


def prepare_workspace_for_rerun(
    workspace: "Workspace",
    engine_flow,
    *,
    preserve_user_inputs: bool = False,
) -> None:
    """Delete old run artifacts and restore runtime files before a full-flow rerun.

    With preserve_user_inputs=True (the rerun default, GUI and CLI alike) the
    workspace's current configuration and parameter values are retained. Pass
    False to make the reset explicit: the template runtime parameters
    (die/core) are restored and the generated configs refreshed.
    """
    import os
    from contextlib import ExitStack
    from uuid import uuid4

    from chipcompiler.data.workspace.config import (
        workspace_config_path as workspace_config_toml_path,
    )
    from chipcompiler.data.workspace.refresh import refresh_workspace_config
    from chipcompiler.storage.generation.lock import generation_store_lock
    from chipcompiler.storage.generation.paths import open_dir_nofollow, verify_dir_fd_identity
    from chipcompiler.storage.generation.pins import require_unpinned
    from chipcompiler.storage.generation.tree import remove_workspace_tree
    from chipcompiler.storage.ledger.writer import ledger_lock

    workspace_root = Path(workspace.directory).resolve()
    directories: set[Path] = set()
    for step in engine_flow.workspace_steps:
        if not step.directory:
            continue
        directory = Path(step.directory).absolute()
        if directory.parent != workspace_root or directory.is_symlink():
            raise ValueError(f"refusing to delete unsafe step directory: {directory}")
        directories.add(directory)

    # Match save_ledger's lock order and exclude new readers through removal.
    with ledger_lock(workspace.flow), ExitStack() as locks:
        stores = {}
        for directory in sorted(directories):
            root = directory / ".generations"
            fd = locks.enter_context(generation_store_lock(root, create=False))
            if fd is not None:
                require_unpinned(fd)
                stores[directory] = fd

        # Persist Unstart and drop generation pointers before the first unlink.
        # An interrupted cleanup can then be retried at the same snapshot revision.
        if engine_flow.clear_states() is False:
            raise OSError("Failed to persist flow reset")
        for directory in sorted(directories):
            if directory in stores:
                # Detach the published store before unsealing. A partial tree is
                # private to this step and will be removed on the next reset.
                step_fd = open_dir_nofollow(directory)
                try:
                    verify_dir_fd_identity(stores[directory], directory / ".generations")
                    os.rename(
                        ".generations",
                        f".retired-{uuid4().hex}",
                        src_dir_fd=step_fd,
                        dst_dir_fd=step_fd,
                    )
                finally:
                    os.close(step_fd)
            remove_workspace_tree(directory)

    parameter_path = workspace.parameters.path or workspace_config_toml_path(workspace_root)
    workspace.parameters.path = Path(parameter_path)
    _reset_workspace_checklist(workspace)
    replay_view = workspace_root / "home" / "replay-view.json"
    if replay_view.is_symlink() or replay_view.is_file():
        replay_view.unlink(missing_ok=True)
    if not preserve_user_inputs:
        _reset_workspace_runtime_parameters(workspace)
        refresh_workspace_config(workspace)

    if hasattr(engine_flow, "engine_db"):
        engine_flow.engine_db = None
    if hasattr(engine_flow, "workspace_steps"):
        engine_flow.workspace_steps.clear()
    if hasattr(engine_flow, "create_step_workspaces"):
        # Reset/derive preparation must not require optional execution tools;
        # dependency checks belong to the subsequent flow run.
        try:
            engine_flow.create_step_workspaces(executable_steps=set())
        except TypeError as exc:
            # Keep compatibility with lightweight EngineFlow test doubles and
            # older embedders that predate the executable_steps keyword.
            if "executable_steps" not in str(exc):
                raise
            engine_flow.create_step_workspaces()
