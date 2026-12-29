from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.data.pdk import PDK, get_pdk

from .common import ConfigTarget, ParamSchema, PdkVariant, config_param

CORE_MARGIN = ParamSchema(
    "floorplan.core_margin",
    "floorplan",
    "core_margin",
    "list[float]",
    [2, 2],
    "pre_floorplan",
    "Core margin in micrometers [horizontal, vertical]",
    {"core": "margin"},
    unit="um",
    quality_topics=("capacity",),
    example="[2, 2]",
    pdk_variants={"sg13g2": PdkVariant([17.5, 17.5])},
    config_target=ConfigTarget("floorplan", ("die_builder", "margin", "left_micron"), element=0),
    extra_config_targets=(
        ConfigTarget("floorplan", ("die_builder", "margin", "right_micron"), element=0),
        ConfigTarget("floorplan", ("die_builder", "margin", "top_micron"), element=1),
        ConfigTarget("floorplan", ("die_builder", "margin", "bottom_micron"), element=1),
    ),
)

FLOORPLAN_MODE_PARAMS = (
    "floorplan.core_margin",
    "floorplan.io_placer.io_cell.definition_file_path",
    "floorplan.io_placer.io_cell.definition",
    "floorplan.pdn_generator.core_power_net",
    "floorplan.pdn_generator.core_ground_net",
    "floorplan.pdn_generator.source_mode",
    "floorplan.pdn_generator.io_core_connect",
    "floorplan.pdn_generator.global_connect",
    "floorplan.pdn_generator.stripe",
    "floorplan.pdn_generator.ring",
    "floorplan.pdn_generator.connect_layers",
)


def _floorplan_template(pdk: PDK | str | None, io_mode: object) -> tuple[PDK, Path, str, dict]:
    from chipcompiler.data.workspace.tool_configs import tool_config

    profile = pdk if isinstance(pdk, PDK) else get_pdk(pdk or "", validate=False)
    configs = Path(__file__).resolve().parents[2] / "tools" / "ecc" / "configs"
    mode = "io_cell" if io_mode == "io_cell" else ""
    return profile, configs, mode, tool_config(configs, "floorplan_ecc.json", profile, mode=mode)


def _normalize_margin_scalar(value: int | float) -> int | float:
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _has_pdk_margin_override(configs: Path, profile: PDK, mode: str) -> bool:
    from chipcompiler.data.workspace.tool_configs import override_paths
    from chipcompiler.utility import json_read_strict

    for path in override_paths(configs, "floorplan_ecc.json", profile, mode):
        if not path.is_file():
            continue
        data = json_read_strict(path)
        die_builder = data.get("die_builder") if isinstance(data, dict) else None
        if isinstance(die_builder, dict) and isinstance(die_builder.get("margin"), dict):
            return True
    return False


def pdn_defaults(pdk: PDK | str | None, io_mode: object) -> dict[str, list[dict[str, object]]]:
    """Read the versioned core/chip mesh, preserving PDK-carried overrides."""
    *_, config = _floorplan_template(pdk, io_mode)
    return {name: config["pdn_generator"][name] for name in ("stripe", "connect_layers")}


def floorplan_mode_defaults(pdk: PDK | str | None, io_mode: object) -> dict[str, object]:
    """Read every floorplan parameter default that varies with PDK or IO mode."""

    profile, configs, mode, config = _floorplan_template(pdk, io_mode)
    if _has_pdk_margin_override(configs, profile, mode):
        margin = config["die_builder"]["margin"]
        core_margin: object = [
            _normalize_margin_scalar(margin["left_micron"]),
            _normalize_margin_scalar(margin["top_micron"]),
        ]
    else:
        core_margin = deepcopy(CORE_MARGIN.default_for(profile.name or None))
    pdn = config["pdn_generator"]
    return {
        "floorplan.core_margin": core_margin,
        "floorplan.io_placer.io_cell.definition_file_path": (
            config["io_placer"]["io_cell"]["definition_file_path"]
        ),
        "floorplan.io_placer.io_cell.definition": (
            config["io_placer"]["io_cell"].get("definition", {})
        ),
        "floorplan.pdn_generator.core_power_net": pdn["core_power_net"],
        "floorplan.pdn_generator.core_ground_net": pdn["core_ground_net"],
        "floorplan.pdn_generator.source_mode": pdn.get("source_mode", "mesh"),
        "floorplan.pdn_generator.io_core_connect": pdn["io_core_connect"],
        "floorplan.pdn_generator.global_connect": pdn["global_connect"],
        "floorplan.pdn_generator.stripe": pdn["stripe"],
        "floorplan.pdn_generator.ring": pdn.get("ring", []),
        "floorplan.pdn_generator.connect_layers": pdn["connect_layers"],
    }


def is_explicit_core_margin(parameters: Mapping[str, Any]) -> bool:
    """Whether ``floorplan.core_margin`` was explicitly set rather than left at template default."""
    recorded = parameters.get("_param_sources")
    if isinstance(recorded, Mapping) and "floorplan.core_margin" in recorded:
        return True
    journal = parameters.get("workspace_param_overrides")
    if isinstance(journal, list) and any(
        isinstance(item, dict) and item.get("key") == "floorplan.core_margin" for item in journal
    ):
        return True
    core = parameters.get("core")
    margin = core.get("margin") if isinstance(core, dict) else None
    if not isinstance(margin, list | tuple):
        return False

    pdk_name = str(parameters.get("pdk") or "").lower() or None
    default_margin = CORE_MARGIN.default_for(pdk_name)
    return isinstance(default_margin, list | tuple) and list(margin) != list(default_margin)


SCHEMAS = (
    config_param(
        "floorplan.die_builder.die_size.width_micron",
        "floorplan",
        ("die_builder", "die_size", "width_micron"),
        100.1,
        applies="pre_floorplan",
        unit="um",
        description="Die width in micrometers when die_builder.mode is die_size.",
    ),
    config_param(
        "floorplan.die_builder.die_size.height_micron",
        "floorplan",
        ("die_builder", "die_size", "height_micron"),
        246.6,
        applies="pre_floorplan",
        unit="um",
        description="Die height in micrometers when die_builder.mode is die_size.",
    ),
    config_param(
        "floorplan.die_builder.mode",
        "floorplan",
        ("die_builder", "mode"),
        "die_util",
        applies="pre_floorplan",
        description=(
            "Floorplan sizing mode: derive area from utilization or use explicit die dimensions."
        ),
        choices=("die_util", "die_size"),
    ),
    config_param(
        "floorplan.die_builder.site_name",
        "floorplan",
        ("die_builder", "site_name"),
        "",
        applies="pre_floorplan",
        description="PDK site name for standard-cell placement rows.",
    ),
    config_param(
        "floorplan.ifp.thread_number",
        "floorplan",
        ("ifp", "thread_number"),
        16,
        applies="pre_floorplan",
        description="Number of parallel threads used by the iFP floorplan engine.",
        range=(1, 256),
    ),
    config_param(
        "floorplan.io_placer.mode",
        "floorplan",
        ("io_placer", "mode"),
        "auto",
        applies="pre_floorplan",
        description=(
            "IO placement mode: auto/file places IO pins; io_cell automatically places pad cells."
        ),
        choices=("auto", "file", "io_cell"),
    ),
    config_param(
        "floorplan.io_placer.io_cell.mode",
        "floorplan",
        ("io_placer", "io_cell", "mode"),
        "auto",
        applies="pre_floorplan",
        description=(
            "IO cell ring placement in io_cell mode: auto lets iFP place the pads; file "
            "places every ring cell from io_cell.file_path."
        ),
        choices=("auto", "file"),
    ),
    config_param(
        "floorplan.io_placer.io_cell.file_path",
        "floorplan",
        ("io_placer", "io_cell", "file_path"),
        "",
        applies="pre_floorplan",
        description=(
            "IO cell placement file for io_cell.mode file: one '<instance> <edge> "
            "<offset_um> [master] [orient]' line per ring cell. Use an absolute path."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.definition_file_path",
        "floorplan",
        ("io_placer", "io_cell", "definition_file_path"),
        "",
        applies="pre_floorplan",
        description=(
            "Optional external IO cell definition JSON path in io_cell mode. ICS55 embeds its "
            "default definition directly in floorplan.io_placer.io_cell.definition; set an "
            "absolute path here to load an external definition file."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.definition",
        "floorplan",
        ("io_placer", "io_cell", "definition"),
        {},
        applies="pre_floorplan",
        description=(
            "Inline IO cell ring definition (corner, power groups, ring cells, fillers, and "
            "bondpads). ICS55 populates this automatically in io_cell mode."
        ),
        type="json",
    ),
    config_param(
        "floorplan.io_placer.io_cell.power.target_group_spacing",
        "floorplan",
        ("io_placer", "io_cell", "power", "target_group_spacing"),
        1000.0,
        applies="pre_floorplan",
        unit="um",
        description=(
            "Maximum edge spacing between IO power groups in micrometers; must be positive."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.power.max_signals_per_group",
        "floorplan",
        ("io_placer", "io_cell", "power", "max_signals_per_group"),
        16,
        applies="pre_floorplan",
        description=("Maximum signal IO cells per power group (SSO constraint); set 0 to disable."),
        range=(0, None),
    ),
    config_param(
        "floorplan.io_placer.io_cell.power.min_groups_per_side",
        "floorplan",
        ("io_placer", "io_cell", "power", "min_groups_per_side"),
        1,
        applies="pre_floorplan",
        description="Minimum IO power groups placed on each die edge.",
        range=(1, None),
    ),
    config_param(
        "floorplan.io_placer.io_cell.power.groups_per_side",
        "floorplan",
        ("io_placer", "io_cell", "power", "groups_per_side"),
        {},
        applies="pre_floorplan",
        description=(
            "Explicit IO power group count override as an edge map "
            "({'all': N} or {'bottom'/'right'/'top'/'left': N}); empty enables automatic sizing."
        ),
        type="json",
    ),
    config_param(
        "floorplan.io_placer.io_cell.vss_filler.enable",
        "floorplan",
        ("io_placer", "io_cell", "vss_filler", "enable"),
        default=False,
        applies="pre_floorplan",
        description=(
            "Replace wide IO ring filler spans with unbonded VSS ground IO cells "
            "(preserving standard filler buffers at forbidden adjacencies and remainders)."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.vss_filler.master",
        "floorplan",
        ("io_placer", "io_cell", "vss_filler", "master"),
        default="",
        applies="pre_floorplan",
        description=(
            "IO ground cell master used when vss_filler is enabled; empty automatically "
            "selects the core ground IO cell from the active IO cell definition."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.vss_filler.connect_to_core",
        "floorplan",
        ("io_placer", "io_cell", "vss_filler", "connect_to_core"),
        default=True,
        applies="pre_floorplan",
        description=(
            "Opportunistically connect in-projection VSS filler cells to the core ground "
            "power ring or mesh during post_floorplan."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.auto_resize.enable",
        "floorplan",
        ("io_placer", "io_cell", "auto_resize", "enable"),
        default=True,
        applies="pre_floorplan",
        description="Allow iFP to enlarge the die when the IO cell ring does not fit.",
    ),
    config_param(
        "floorplan.io_placer.io_cell.bond_pad.enable",
        "floorplan",
        ("io_placer", "io_cell", "bond_pad", "enable"),
        default=False,
        applies="pre_floorplan",
        description=(
            "Place wirebond pad overlays on bondable IO cells during pre_floorplan "
            "using the bond_pads section of the active IO cell definition."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.bond_pad.spread_for_single_row",
        "floorplan",
        ("io_placer", "io_cell", "bond_pad", "spread_for_single_row"),
        default=False,
        applies="pre_floorplan",
        description=(
            "In auto io_cell mode, insert fillers between bondable IO cells to fit single-row "
            "bondpads; false (default) keeps active IO cells abutted and uses staggered bondpads."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_cell.bond_pad.exclude_instances",
        "floorplan",
        ("io_placer", "io_cell", "bond_pad", "exclude_instances"),
        [],
        applies="pre_floorplan",
        description=(
            "IO cell instance names to leave unbonded when native bondpad placement is enabled."
        ),
    ),
    config_param(
        "floorplan.io_placer.io_layer_list",
        "floorplan",
        ("io_placer", "io_layer_list"),
        [],
        applies="pre_floorplan",
        description="Metal layers allowed for IO pin placement.",
    ),
    config_param(
        "floorplan.macro_placer.macro_placement_halo",
        "floorplan",
        ("macro_placer", "macro_placement_halo"),
        3.0,
        applies="pre_floorplan",
        unit="um",
        description=(
            "Placement halo around macros in micrometers where standard cells cannot be placed."
        ),
    ),
    config_param(
        "floorplan.macro_placer.macro_routing_halo",
        "floorplan",
        ("macro_placer", "macro_routing_halo"),
        3.0,
        applies="pre_floorplan",
        unit="um",
        description="Routing halo around macros in micrometers where routing is prohibited.",
    ),
    config_param(
        "floorplan.pdn_generator.core_power_net",
        "floorplan",
        ("pdn_generator", "core_power_net"),
        "",
        applies="pre_floorplan",
        description=(
            "Core POWER net for rails and stripes; required when multiple power domains exist."
        ),
    ),
    config_param(
        "floorplan.pdn_generator.core_ground_net",
        "floorplan",
        ("pdn_generator", "core_ground_net"),
        "",
        applies="pre_floorplan",
        description=(
            "Core GROUND net for rails and stripes; required when multiple ground domains exist."
        ),
    ),
    config_param(
        "floorplan.pdn_generator.source_mode",
        "floorplan",
        ("pdn_generator", "source_mode"),
        "mesh",
        applies="pre_floorplan",
        description=(
            "Power-source export mode for power.ploc: mesh exports top-stripe mesh intersections "
            "(core-only blocks), io_pads exports designated external IO pad landings from "
            "the active IO cell definition, and external skips native power.ploc generation."
        ),
        choices=("mesh", "io_pads", "external"),
    ),
    config_param(
        "floorplan.pdn_generator.io_core_connect",
        "floorplan",
        ("pdn_generator", "io_core_connect"),
        {"enable": False},
        applies="pre_floorplan",
        description=(
            "IO-to-core power connection options. Set enable and fail_on_unresolved to true "
            "for pad-based designs; omitted nets/layers follow the core supplies and stripes."
        ),
        type="json",
    ),
    config_param(
        "floorplan.pdn_generator.global_connect",
        "floorplan",
        ("pdn_generator", "global_connect"),
        [
            {"net_name": "VDD", "instance_pin_name": "VDD", "is_power": True},
            {"net_name": "VSS", "instance_pin_name": "VSS", "is_power": False},
        ],
        applies="pre_floorplan",
        description=(
            "Global power and ground net-to-instance-pin connection declarations. "
            "ICS55 v2 adds VNW/VPW well-tie connections via its PDK override."
        ),
        type="json",
    ),
    config_param(
        "floorplan.pdn_generator.rail",
        "floorplan",
        ("pdn_generator", "rail"),
        [],
        applies="pre_floorplan",
        description="Standard-cell row power-rail layers and widths in micrometers.",
        type="json",
    ),
    config_param(
        "floorplan.pdn_generator.stripe",
        "floorplan",
        ("pdn_generator", "stripe"),
        [],
        applies="pre_floorplan",
        description=(
            "Power-stripe layers, widths, pitches, and offsets in micrometers. "
            "ICS55 io_cell mode adds T4M2/RDL by default; an explicit list replaces the default."
        ),
        type="json",
    ),
    config_param(
        "floorplan.pdn_generator.ring",
        "floorplan",
        ("pdn_generator", "ring"),
        [],
        applies="pre_floorplan",
        description=(
            "Core power-ring groups (layers, widths, spacings, core/pad offsets, and nets). "
            "Defaults to empty; an explicit list replaces the default."
        ),
        type="json",
    ),
    config_param(
        "floorplan.pdn_generator.connect_layers",
        "floorplan",
        ("pdn_generator", "connect_layers"),
        [],
        applies="pre_floorplan",
        description=(
            "Routing-layer pairs connected by power-distribution vias. "
            "ICS55 io_cell mode extends MET5 through T4M2 to RDL by default."
        ),
        type="json",
    ),
    config_param(
        "floorplan.phy_placer.well_tap.cell_name",
        "floorplan",
        ("phy_placer", "well_tap", "cell_name"),
        "",
        applies="pre_floorplan",
        description="PDK well-tap cell inserted into standard-cell rows.",
    ),
    config_param(
        "floorplan.phy_placer.well_tap.distance_micron",
        "floorplan",
        ("phy_placer", "well_tap", "distance_micron"),
        58.0,
        applies="pre_floorplan",
        unit="um",
        description="Well-tap insertion pitch in micrometers.",
    ),
    config_param(
        "floorplan.phy_placer.side_endcap.left_cell_name",
        "floorplan",
        ("phy_placer", "side_endcap", "left_cell_name"),
        "",
        applies="pre_floorplan",
        description="Endcap cell placed at the left edge of each standard-cell row.",
    ),
    config_param(
        "floorplan.phy_placer.side_endcap.right_cell_name",
        "floorplan",
        ("phy_placer", "side_endcap", "right_cell_name"),
        "",
        applies="pre_floorplan",
        description="Endcap cell placed at the right edge of each standard-cell row.",
    ),
    config_param(
        "floorplan.phy_placer.edge_endcap.top_cell_name_list",
        "floorplan",
        ("phy_placer", "edge_endcap", "top_cell_name_list"),
        [],
        applies="pre_floorplan",
        description="Candidate endcap cells for the die top edge, selected by width.",
    ),
    config_param(
        "floorplan.phy_placer.edge_endcap.bottom_cell_name_list",
        "floorplan",
        ("phy_placer", "edge_endcap", "bottom_cell_name_list"),
        [],
        applies="pre_floorplan",
        description="Candidate endcap cells for the die bottom edge, selected by width.",
    ),
    config_param(
        "floorplan.phy_placer.boundary_tap.top_cell_name_list",
        "floorplan",
        ("phy_placer", "boundary_tap", "top_cell_name_list"),
        [],
        applies="pre_floorplan",
        description="Candidate tap cells for the die top boundary, selected by width.",
    ),
    config_param(
        "floorplan.phy_placer.boundary_tap.bottom_cell_name_list",
        "floorplan",
        ("phy_placer", "boundary_tap", "bottom_cell_name_list"),
        [],
        applies="pre_floorplan",
        description="Candidate tap cells for the die bottom boundary, selected by width.",
    ),
    config_param(
        "floorplan.phy_placer.boundary_tap.rule_micron",
        "floorplan",
        ("phy_placer", "boundary_tap", "rule_micron"),
        30.0,
        applies="pre_floorplan",
        unit="um",
        description="Rule distance for boundary-tap insertion in micrometers.",
    ),
)
