"""Validate configured native inputs at the point the step consumes them."""

from pathlib import Path

from chipcompiler.analysis.diagnostics.origin import tool_error
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import JsonReadError, json_read


def _check_design_bundle(step: EccStep) -> None:
    """Blame a published bundle only when the native loader has no fallback."""
    from chipcompiler.data.handshake.codec import REQ_FILE, load_request
    from chipcompiler.storage.artifacts.handshake import resolve_verified_upstream_directory
    from chipcompiler.tools.ecc.artifact_reuse import existing_input_path

    bundle = step.input.db
    if not bundle or bundle.suffix != ".edb" or bundle.is_file():
        return
    if existing_input_path(step.input.def_) or (
        step.name != "lvs" and existing_input_path(step.input.verilog)
    ):
        return
    if step.directory is None or not (step.directory / REQ_FILE).is_file():
        return
    request = load_request(step.directory)
    source = request.design_source
    if source is None or request.inputs.design.db != bundle:
        return
    verified = resolve_verified_upstream_directory(request.workspace_directory, source)
    if verified is None:
        return
    _, response = verified
    if response.design.db == bundle:
        raise tool_error(
            "step.upstream_artifact_missing",
            "load_data",
            response.step,
            f"{step.name} ECCDB input does not exist: {bundle}",
            {"path": str(bundle), "producer": response.step, "input": "db"},
        )


def check_native_inputs(workspace: Workspace, step: EccStep) -> None:
    _check_design_bundle(step)
    if step.name in {"sta", "power_analysis"}:
        from chipcompiler.tools.ecc.runner import collect_sta_signoff_items, has_parasitics

        if has_parasitics(workspace, step):
            for item in collect_sta_signoff_items(workspace, step):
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
        from chipcompiler.tools.ecc.rcx_artifacts import relocated_rcx_config

        config_path = workspace.config.get("rcx")
        try:
            config = relocated_rcx_config(Path(config_path)) if config_path else {}
        except (JsonReadError, OSError) as exc:
            raise tool_error(
                "rcx.spef_or_tech_missing",
                "read_tech",
                "rcx",
                str(exc),
                {"path": str(config_path), "field": "rcx"},
            ) from exc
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
