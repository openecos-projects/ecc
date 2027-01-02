"""Extend the default ICS55 block mesh over instantiated MET5 hard macros."""

import re
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from chipcompiler.data.config_params.floorplan import pdn_defaults
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.design_input import existing_input_path
from chipcompiler.utility import json_read_object
from chipcompiler.utility.compressed_io import open_text_maybe_gzip

_LEF_DEF_NOISE = re.compile(r'"(?:\\.|[^"\\])*"|#[^\n]*')
_MACRO = re.compile(r"\bMACRO\s+([^\s;]+)\s+(.*?)\bEND\s+\1(?=\s|;|$)", re.I | re.S)


def _blocking_masters(lefs: Iterable[str | Path]) -> set[str]:
    masters = set()
    for path in lefs:
        if not str(path).lower().endswith((".lef", ".lef.gz")):
            continue
        try:
            with open_text_maybe_gzip(path, errors="replace") as stream:
                text = _LEF_DEF_NOISE.sub(" ", stream.read())
        except (OSError, EOFError):
            continue
        for match in _MACRO.finditer(text):
            name, body = match.groups()
            header = re.split(r"\b(?:PIN|OBS)\b", body, maxsplit=1, flags=re.I)[0]
            if re.search(r"\bCLASS\s+BLOCK\b", header, re.I) and re.search(
                r"\bLAYER\s+MET5(?=\s|;)", body, re.I
            ):
                masters.add(name)
    return masters


def _def_has_macro(stream: TextIO, masters: set[str]) -> bool:
    # DEF records can span lines or share one line. Only inspect COMPONENTS.
    tokens = (
        word for line in stream for word in _LEF_DEF_NOISE.sub(" ", line).replace(";", " ").split()
    )
    for word in tokens:
        if word.upper() == "COMPONENTS":
            break
    for word in tokens:
        if word.upper() == "END" and next(tokens, "").upper() == "COMPONENTS":
            break
        if word == "-":
            next(tokens, None)  # instance
            if next(tokens, None) in masters:
                return True
    return False


def _has_blocking_macro(workspace: Workspace, step: EccStep, overrides: dict) -> bool:
    db = workspace.config.get("db")
    db_lefs = json_read_object(db).get_obj("INPUT").get_list("lef_paths") if db else []
    lefs = (
        db_lefs or overrides.get("db", {}).get("INPUT", {}).get("lef_paths") or workspace.pdk.lefs
    )
    masters = _blocking_masters(lefs)
    if not masters:
        return False

    # Match the native loader's DEF priority and compressed input selection.
    def_path = existing_input_path(step.input.def_)
    netlist = existing_input_path(step.input.verilog)
    if not def_path and not netlist:
        def_path = existing_input_path(workspace.design.origin_def)
        netlist = existing_input_path(workspace.design.origin_verilog)
    path = def_path or netlist
    if not path:
        return False
    try:
        with open_text_maybe_gzip(path, errors="replace") as stream:
            if def_path:
                return _def_has_macro(stream, masters)
            text = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', " ", stream.read(), flags=re.S)
    except (OSError, EOFError):
        return False
    names = "|".join(map(re.escape, masters))
    return re.search(rf"\b(?:{names})\s+[^\s(;]+\s*\(", text) is not None


def prepare_post_floorplan_mesh(workspace: Workspace, step: EccStep, floorplan: dict) -> bool:
    """Apply automatic T4M2 if eligible; return whether to use a runtime copy."""
    overrides = workspace.parameters.data.get("config_overrides", {})
    explicit = overrides.get("floorplan", {}).get("pdn_generator", {})
    if "stripe" in explicit or "connect_layers" in explicit:
        # Runtime paths must not dirty the managed hash needed on parameter unset.
        return True
    pdk = workspace.pdk
    pdn = floorplan.get("pdn_generator", {})
    if (
        pdk.config_variant != "ics55-v2"
        or floorplan.get("io_placer", {}).get("mode") == "io_cell"
        or pdn.get("source_mode", "mesh") == "io_pads"
    ):
        return False
    core = pdn_defaults(pdk, "auto")
    if any(pdn.get(key) != value for key, value in core.items()):
        return False
    # pdn_defaults also merges PDK-carried templates, which are user-owned.
    if pdk.root and core != pdn_defaults(replace(pdk, root=None), "auto"):
        return False
    layers = {entry["routing_layer_name"] for entry in core["stripe"]}
    if (
        "MET5" not in layers
        or "T4M2" in layers
        or not _has_blocking_macro(workspace, step, overrides)
    ):
        return False

    chip = pdn_defaults(pdk, "io_cell")
    stripe = next((s for s in chip["stripe"] if s["routing_layer_name"] == "T4M2"), None)
    via = next(
        (
            pair
            for pair in chip["connect_layers"]
            if pair["bottom_routing_layer_name"] == "MET5"
            and pair["top_routing_layer_name"] == "T4M2"
        ),
        None,
    )
    if not stripe or not via:
        return False
    pdn["stripe"].append(stripe)
    pdn["connect_layers"].append(via)
    return True
