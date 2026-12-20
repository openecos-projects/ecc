"""Derive managed configuration files from workspace parameters, PDK and step paths."""

from pathlib import Path

from chipcompiler.utility.path import path_text

from ..parameter import reload_parameter
from ..pdk import invalid_io_liberty_errors
from ..types import StepEnum
from .layout import EccData
from .macro_location import refresh_generated_macro_location
from .models import Workspace, WorkspaceStep
from .paths import build_workspace_config_paths


def _reload_workspace_parameters(workspace: Workspace) -> None:
    parameter_path = workspace.parameters.path
    if parameter_path is None:
        return
    workspace.parameters = reload_parameter(parameter_path, workspace.parameters)


def _load_default_floorplan_config(pdk) -> dict:
    from .tool_configs import tool_config

    root_dir = Path(__file__).resolve().parent.parent.parent
    return tool_config(root_dir / "tools" / "ecc" / "configs", "floorplan_ecc.json", pdk)


def _refresh_emir_config(workspace: Workspace) -> None:
    from chipcompiler.utility import json_read, json_write

    config_path = workspace.config.get(StepEnum.EMIR.value)
    if not config_path:
        return

    config = json_read(config_path)
    if not isinstance(config, dict):
        raise FileNotFoundError(f"EMIR config missing or corrupt: {config_path}")

    technology_path = config_path.parent / "ics55_synthetic.tech"
    if config.get("technology_file_path"):
        return

    if not technology_path.is_file():
        raise FileNotFoundError(f"Workspace EMIR technology file is missing: {technology_path}")
    config["technology_file_path"] = str(technology_path)
    json_write(config_path, config)


def _has_new_floorplan_schema(config: dict) -> bool:
    die_builder = config.get("die_builder")
    macro_placer = config.get("macro_placer")
    io_placer = config.get("io_placer")
    return (
        all(
            key in config
            for key in (
                "ifp",
                "macro_placer",
                "die_builder",
                "io_placer",
                "phy_placer",
                "pdn_generator",
            )
        )
        and isinstance(die_builder, dict)
        and all(key in die_builder for key in ("mode", "margin", "die_util", "die_size"))
        and isinstance(macro_placer, dict)
        and "file_path" in macro_placer
        and isinstance(io_placer, dict)
        and all(key in io_placer for key in ("mode", "file_path"))
    )


def _refresh_sta_config(workspace: Workspace) -> None:
    from chipcompiler.data.workspace.sta_liberty import validate_liberty_groups
    from chipcompiler.utility import json_read_strict, json_write

    sta_path = workspace.config[f"{StepEnum.STA.value}"]
    sta = json_read_strict(sta_path)
    if not isinstance(sta, dict):
        raise TypeError(f"STA config must be a JSON object: {sta_path}")
    validate_liberty_groups(sta.get("liberty", []))
    for liberty in sta.get("liberty", []):
        # /IP/... is the legacy PDK-relative spelling in STA templates.
        # Preserve other absolute paths, including external macro libraries.
        for path_key in ("path", "min_path"):
            if path_key in liberty:
                liberty[path_key] = [
                    str(
                        (workspace.pdk.root or Path(""))
                        / (path.lstrip("/") if path.startswith("/IP/") else path)
                    )
                    for path in liberty[path_key]
                ]
    errors = invalid_io_liberty_errors(
        path
        for liberty in sta.get("liberty", [])
        for path_key in ("path", "min_path")
        for path in liberty.get(path_key, [])
    )
    if errors:
        raise ValueError("STA liberty validation failed:\n  " + "\n  ".join(errors))

    json_write(workspace.config[f"{StepEnum.STA.value}"], sta)


def _refresh_floorplan_config(workspace: Workspace, step: WorkspaceStep | None = None) -> None:
    from chipcompiler.data.workspace.floorplan_pdn import refresh_pdn_defaults
    from chipcompiler.utility import json_read, json_write

    config_path = workspace.config.get(StepEnum.FLOORPLAN.value)
    if not config_path:
        return

    default_floorplan = _load_default_floorplan_config(workspace.pdk)
    floorplan = json_read(config_path) if Path(config_path).exists() else {}
    if not _has_new_floorplan_schema(floorplan):
        floorplan = default_floorplan
    macro_placer = floorplan["macro_placer"]
    for key in ("mode", "route_bottom_layer", "route_top_layer", "macro_placement_halo_explicit"):
        macro_placer.pop(key, None)
    for key, value in default_floorplan["macro_placer"].items():
        macro_placer.setdefault(key, value)

    ifp = floorplan.setdefault("ifp", {})
    default_ifp = default_floorplan.get("ifp", {})
    ifp.setdefault("thread_number", default_ifp.get("thread_number", 16))
    if step is not None:
        workdir = step.data.workdir_for(step.name)
        if workdir:
            ifp["temp_directory_path"] = path_text(workdir)

    default_die_builder = default_floorplan.get("die_builder", {})
    die_builder = floorplan.setdefault("die_builder", {})
    die_builder.setdefault("mode", default_die_builder.get("mode", "die_util"))
    die_builder["site_name"] = workspace.pdk.site_core or die_builder.get(
        "site_name", default_die_builder.get("site_name", "")
    )

    # Margin, utilization and aspect ratio values are written from the workspace
    # parameters by derive_parameter_configs; restore any missing leaf here.
    default_margin = default_die_builder.get("margin", {})
    margin_config = die_builder.setdefault("margin", {})
    for side in ("left", "right", "top", "bottom"):
        margin_config.setdefault(f"{side}_micron", default_margin.get(f"{side}_micron", 10.0))
    default_die_util = default_die_builder.get("die_util", {})
    die_util = die_builder.setdefault("die_util", {})
    die_util.setdefault("aspect_ratio", default_die_util.get("aspect_ratio", 1.0))
    die_util.setdefault("utilization", default_die_util.get("utilization", 0.5))

    default_die_size = default_die_builder.get("die_size", {})
    die_size = die_builder.setdefault("die_size", {})
    die_size.setdefault("width_micron", default_die_size.get("width_micron", 100.1))
    die_size.setdefault("height_micron", default_die_size.get("height_micron", 246.6))
    die = workspace.parameters.data.get("die", {})
    die_dimensions = die.get("size") if isinstance(die, dict) else None
    if isinstance(die_dimensions, list) and len(die_dimensions) >= 2:
        die_size["width_micron"] = die_dimensions[0]
        die_size["height_micron"] = die_dimensions[1]
        die_builder["mode"] = "die_size"
    phy_placer = floorplan.setdefault("phy_placer", {})
    well_tap = phy_placer.setdefault("well_tap", {})
    well_tap["cell_name"] = workspace.pdk.tap_cell or well_tap.get("cell_name", "")
    well_tap.setdefault("distance_micron", 58.0)

    side_endcap = phy_placer.setdefault("side_endcap", {})
    side_endcap["left_cell_name"] = workspace.pdk.end_cap or side_endcap.get("left_cell_name", "")
    side_endcap["right_cell_name"] = workspace.pdk.end_cap or side_endcap.get("right_cell_name", "")

    refresh_pdn_defaults(
        floorplan,
        workspace.parameters.data,
        workspace.pdk,
        config_dir=Path(config_path).parent,
        workspace_dir=Path(workspace.directory) if workspace.directory else None,
    )
    json_write(config_path, floorplan)

    from chipcompiler.data.parameter_targets import derive_parameter_configs

    derive_parameter_configs(
        workspace.config, workspace.parameters.data, only=(StepEnum.FLOORPLAN.value,)
    )


def _ensure_writable(path: str | Path):
    import os
    import stat
    from contextlib import suppress

    with suppress(OSError):
        os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR | stat.S_IXUSR)

    for root, dirs, files in os.walk(path):
        for name in dirs:
            target = os.path.join(root, name)
            with suppress(OSError):
                os.chmod(target, os.stat(target).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        for name in files:
            target = os.path.join(root, name)
            with suppress(OSError):
                os.chmod(target, os.stat(target).st_mode | stat.S_IWUSR)


def _rcx_temperature_key(temperature) -> str:
    try:
        numeric = float(temperature)
        return str(int(numeric)) if numeric.is_integer() else f"{numeric:.12g}"
    except (TypeError, ValueError):
        return str(temperature)


def _rcx_temperature_token(temperature) -> str:
    return _rcx_temperature_key(temperature).replace(".", "p").replace("-", "m") + "C"


def init_workspace_config(workspace: Workspace) -> None:
    """Create workspace-level configs, then refresh parameter/PDK-derived fields."""
    if not workspace.config:
        workspace.config = build_workspace_config_paths(workspace)

    from .tool_configs import write_missing_tool_configs

    write_missing_tool_configs(workspace)
    _ensure_writable(workspace.config["dir"])

    refresh_workspace_config(workspace)


def refresh_workspace_config(workspace: Workspace) -> None:
    """Reload the workspace configuration and refresh configs derived from parameters/PDK."""
    from chipcompiler.data.parameter_targets import derive_parameter_configs
    from chipcompiler.utility import json_read, json_write

    from .parameters import refresh_dreamplace_config

    _reload_workspace_parameters(workspace)

    if not workspace.config:
        workspace.config = build_workspace_config_paths(workspace)

    refresh_generated_macro_location(workspace)

    db = json_read(workspace.config["db"])
    if "INPUT" not in db or "LayerSettings" not in db:
        raise FileNotFoundError(
            f"DB config missing or corrupt (no 'INPUT' or 'LayerSettings' key): "
            f"{workspace.config['db']}"
        )
    db["INPUT"]["tech_lef_path"] = str(workspace.pdk.tech or "")
    db["INPUT"]["lef_paths"] = [str(path) for path in workspace.pdk.lefs]
    db["INPUT"]["lib_path"] = [str(path) for path in workspace.pdk.libs]
    db["INPUT"]["sdc_path"] = str(workspace.pdk.sdc or "")
    db["INPUT"]["spef"] = str(workspace.pdk.spef or "")
    if not json_write(workspace.config["db"], db):
        raise OSError(f"Failed to write DB config: {workspace.config['db']}")

    filler_path = workspace.config[f"{StepEnum.FILLER.value}"]
    filler = json_read(filler_path)
    if not isinstance(filler, dict):
        raise FileNotFoundError(f"Filler config missing or corrupt: {filler_path}")
    min_filler_width = filler.get("-min_filler_width")
    if min_filler_width is None:
        raise ValueError(f"filler config requires -min_filler_width: {filler_path}")
    # Validate only: the merged config also carries the PDK's filler-master
    # selection under MJ, which must survive refresh.
    if not filler_path.is_file():
        raise FileNotFoundError(f"Filler config missing: {filler_path}")

    cts = json_read(workspace.config[f"{StepEnum.CTS.value}"])
    if not cts:
        raise FileNotFoundError(
            f"CTS config missing or corrupt: {workspace.config[f'{StepEnum.CTS.value}']}"
        )
    cts["buffer_type"] = workspace.pdk.buffers
    json_write(workspace.config[f"{StepEnum.CTS.value}"], cts)

    router = json_read(workspace.config[f"{StepEnum.ROUTING.value}"])
    if "RT" not in router:
        raise FileNotFoundError(
            f"Routing config missing or corrupt (no 'RT' key): "
            f"{workspace.config[f'{StepEnum.ROUTING.value}']}"
        )

    _refresh_floorplan_config(workspace)
    derive_parameter_configs(workspace.config, workspace.parameters.data)
    _refresh_emir_config(workspace)

    refresh_dreamplace_config(workspace)

    from .config_manifest import record_derived_config
    from .config_overrides import apply_config_overrides

    apply_config_overrides(workspace.config, workspace.parameters.data)
    cts_path = workspace.config[f"{StepEnum.CTS.value}"]
    cts = json_read(cts_path)
    if not cts.get("buffer_type") and workspace.pdk.buffers:
        cts["buffer_type"] = workspace.pdk.buffers
        if not json_write(cts_path, cts):
            raise OSError(f"Failed to restore PDK CTS buffers: {cts_path}")
    # Expand PDK-relative liberty paths only after overrides are applied:
    # explicit sta.liberty parameters carry the same PDK-relative defaults,
    # and re-applying them above must not resurrect unexpanded paths.
    _refresh_sta_config(workspace)
    from .rcx_config import refresh_rcx_config
    from .timing_constraints import generate_timing_scripts

    refresh_rcx_config(workspace)
    generate_timing_scripts(workspace)
    from .floorplan_pdn import sync_bondpad_libraries

    sync_bondpad_libraries(workspace, write_sdc=True)
    record_derived_config(workspace)


def update_step_config(workspace: Workspace, step: WorkspaceStep) -> None:
    """Update only step-dependent workspace config fields."""
    from chipcompiler.utility import json_read, json_write

    if not workspace.config:
        workspace.config = build_workspace_config_paths(workspace)

    db = json_read(workspace.config["db"])
    if "INPUT" not in db or "OUTPUT" not in db:
        raise FileNotFoundError(
            f"DB config missing or corrupt (no 'INPUT' or 'OUTPUT' key): {workspace.config['db']}"
        )
    db["INPUT"]["def_path"] = path_text(step.input.def_)
    db["INPUT"]["verilog_path"] = path_text(step.input.verilog)
    db["OUTPUT"]["output_dir_path"] = path_text(step.output.dir)
    json_write(workspace.config["db"], db)

    if step.name in {StepEnum.PRE_FLOORPLAN.value, StepEnum.POST_FLOORPLAN.value}:
        _refresh_floorplan_config(workspace, step=step)
        from .config_overrides import apply_config_overrides

        apply_config_overrides(workspace.config, workspace.parameters.data)
        # Overrides replay raw PDK-relative sta.liberty defaults; re-expand
        # them so a mid-run step build cannot resurrect unexpanded paths.
        _refresh_sta_config(workspace)
        from .rcx_config import refresh_rcx_config

        refresh_rcx_config(workspace)
        from .floorplan_pdn import sync_bondpad_libraries

        sync_bondpad_libraries(workspace, write_sdc=False)

    if step.name == StepEnum.ROUTING.value and isinstance(step.data, EccData):
        router = json_read(workspace.config[f"{StepEnum.ROUTING.value}"])
        if "RT" not in router:
            raise FileNotFoundError(
                f"Routing config missing or corrupt (no 'RT' key): "
                f"{workspace.config[f'{StepEnum.ROUTING.value}']}"
            )
        router["RT"]["-temp_directory_path"] = path_text(
            step.data.steps.get(StepEnum.ROUTING.value)
        )
        json_write(workspace.config[f"{StepEnum.ROUTING.value}"], router)

    if step.name == StepEnum.RCX.value:
        from .rcx_config import refresh_rcx_config

        refresh_rcx_config(workspace)
        from .floorplan_pdn import sync_bondpad_libraries

        sync_bondpad_libraries(workspace, write_sdc=False)
        rcx = json_read(workspace.config[f"{StepEnum.RCX.value}"])
        if not rcx:
            raise FileNotFoundError(
                f"RCX config missing or corrupt: {workspace.config[f'{StepEnum.RCX.value}']}"
            )
        rcx_output_dir = path_text(step.data.dir)
        spef_design_name = workspace.design.top_module or workspace.design.name
        rcx["output"] = rcx_output_dir
        suffix = ".spef.gz" if rcx.get("compress_spef") is True else ".spef"
        for corner in rcx.get("corners", []):
            corner_name = corner.get("name", "")
            if corner_name:
                temperatures = corner.get("temperature", [25]) or [25]
                corner["spef_file"] = [
                    {
                        _rcx_temperature_key(temperature): (
                            f"{rcx_output_dir}/"
                            f"{spef_design_name}_{corner_name}_"
                            f"{_rcx_temperature_token(temperature)}{suffix}"
                        )
                    }
                    for temperature in temperatures
                ]
        json_write(workspace.config[f"{StepEnum.RCX.value}"], rcx)

    # Step-dependent paths are written after the common parameter/PDK refresh.
    # Record the final managed JSON state so refresh detects only later edits.
    from .config_manifest import record_derived_config

    record_derived_config(workspace)
