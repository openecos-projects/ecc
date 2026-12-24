"""Validate configured native inputs at the point the step consumes them."""

from pathlib import Path

from chipcompiler.analysis.diagnostics.origin import tool_error
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read


def check_native_inputs(workspace: Workspace, step: EccStep) -> None:
    if step.name in {"sta", "power_analysis"}:
        from chipcompiler.tools.ecc.runner import collect_sta_signoff_items, has_parasitics

        if has_parasitics(workspace, step):
            from chipcompiler.tools.ecc.runner import typical_signoff_item

            items = collect_sta_signoff_items(workspace, step)
            if step.name == "power_analysis":
                typical = typical_signoff_item(items)
                items = [typical] if typical else []
            for item in items:
                path = Path(item["spef_file"])
                if not path.is_file():
                    facts = {"path": str(path), "corner": item["rcx_corner"]}
                    if path != workspace.pdk.spef:
                        facts["producer"] = "rcx"
                    raise tool_error(
                        "sta.spef_missing"
                        if step.name == "sta"
                        else "step.upstream_artifact_missing",
                        "read_spef",
                        "rcx",
                        f"{step.name} SPEF does not exist: {path}",
                        facts,
                    )
    elif step.name == "rcx":
        config = json_read(workspace.config.get("rcx", ""))
        mapping_file = config.get("mapping_file")
        if not mapping_file or not Path(mapping_file).is_file():
            raise tool_error(
                "rcx.spef_or_tech_missing",
                "read_tech",
                "rcx",
                f"RCX mapping_file is missing: {mapping_file}",
                {"path": mapping_file or "", "field": "mapping_file", "corner": None},
            )
        for record in config.get("corners", []):
            for key in ("process_file", "captab_file"):
                path = record.get(key)
                if not path or not Path(path).is_file():
                    raise tool_error(
                        "rcx.spef_or_tech_missing",
                        "read_tech",
                        "rcx",
                        f"RCX {key} is missing: {path}",
                        {"path": path or "", "field": key, "corner": record.get("name")},
                    )
    elif step.name == "post_floorplan":
        path = workspace.config.get("macro_location")
        if path and not Path(path).is_file():
            raise tool_error(
                "post_floorplan.macro_location_mismatch",
                "macro_location",
                "macro_placement",
                f"Missing macro location file: {path}",
                {"path": str(path)},
            )
        config = json_read(workspace.config.get("floorplan", ""))
        pdn = config.get("pdn_generator", {})
        for section, key in (
            ("global_connect", "net_name"),
            ("stripe", "routing_layer_name"),
            ("rail", "routing_layer_name"),
        ):
            for item in pdn.get(section, []):
                if not item.get(key):
                    raise tool_error(
                        "post_floorplan.pdn_error",
                        "pdn",
                        "post_floorplan",
                        f"PDN {section} entry requires {key}",
                        {"section": section, "field": key},
                    )
