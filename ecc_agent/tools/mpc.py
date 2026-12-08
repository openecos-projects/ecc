"""Offline checks for the mpc66-v1 declaration and macro metadata."""

import re
from pathlib import Path

from ecc_agent.policy import read_object

from .local_project import LocalProject

_PORTS = {
    "clock": ("input", ""),
    "reset": ("input", ""),
    "io_in": ("input", "[65:0]"),
    "io_out": ("output", "[65:0]"),
    "io_oe": ("output", "[65:0]"),
}
_PORT = re.compile(
    r"(?:(input|output|inout)\b\s*)?(?:(?:wire|logic|reg|var|signed|unsigned)\b\s*)*"
    r"(\[\s*\d+\s*:\s*\d+\s*\])?\s*([A-Za-z_][\w$]*)"
)


def _ports(header: str, body: str) -> dict[str, tuple[str, str]]:
    names = [name.strip() for name in header.split(",")]
    declarations = names
    legacy = all(re.fullmatch(r"[\w$]+", name) for name in names)
    if legacy:
        declarations = [
            port.strip()
            for declaration in re.findall(r"\b((?:input|output|inout)\s+[^;]+);", body)
            for port in declaration.split(",")
        ]
    result = {}
    direction, width = "", ""
    for declaration in declarations:
        match = _PORT.fullmatch(declaration)
        if match is None:
            return {}
        current, packed, name = match.groups()
        if current:
            direction, width = current, re.sub(r"\s", "", packed or "")
        if name in result:
            return {}
        result[name] = (direction, width)
    if legacy and (set(names) != result.keys() or len(names) != len(result)):
        return {}
    return result


def matches_mpc_ports(header: str, body: str) -> bool:
    return re.search(r"\bparameter\b", body) is None and _ports(header, body) == _PORTS


def _valid_rtl(path: Path, top: str) -> bool:
    text = re.sub(r"//[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
    declaration = re.search(
        rf"\bmodule\s+{re.escape(top)}\s*\((.*?)\)\s*;(.*?)\bendmodule\b",
        text,
        re.S,
    )
    if declaration is None:
        return False
    header, body = declaration.groups()
    return matches_mpc_ports(header, body)


def validate_mpc(project: LocalProject, rtl: str | None = None) -> dict[str, object]:
    mpc = project.manifest.get("mpc")
    if not isinstance(mpc, dict):
        return {"valid": False, "issues": ["project.json has no MPC declaration"]}
    issues = []
    if mpc.get("interface_name") != "mpc66-v1":
        issues.append("mpc.interface_name must be mpc66-v1")
    for key in ("resource_id", "display_name", "installed_version"):
        value = mpc.get(key)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"mpc.{key} is required")
    resource_id = mpc.get("resource_id")
    if (
        isinstance(resource_id, str)
        and resource_id.strip()
        and (not resource_id.strip().startswith("mpc:") or len(resource_id.strip()) <= 4)
    ):
        issues.append("mpc.resource_id must be an MPC id")
    root = project.guard.resolve(project.path / mpc.get("path", "."))
    paths = [mpc["macro_path"]] if mpc.get("macro_path") else ["macro.json", "macro.json.in"]
    macro_path = next(
        (path for name in paths if (path := project.guard.resolve(root / name)).is_file()), None
    )
    macro = read_object(macro_path) if macro_path else {}
    source_root = macro_path.parent if macro_path else root
    if macro_path is None:
        issues.append("Missing macro.json or macro.json.in")
    for key, field in (("interface", "interface_name"), ("uid", "uid"), ("cell", "cell_name")):
        if key in macro and field in mpc and macro[key] != mpc[field]:
            issues.append(f"Macro metadata {key} does not match mpc.{field}")
    if macro.get("cell") and macro.get("top") and macro["cell"] != macro["top"]:
        issues.append("Macro cell and top do not match")
    design = project.manifest.get("base_design", {})
    top = macro.get("top") or mpc.get("cell_name") or design.get("top_module") or "MacroTop"
    if rtl is not None:
        sources = [project.path / rtl]
    else:
        rtl_config = macro.get("rtl")
        macro_sources = rtl_config.get("sources") if isinstance(rtl_config, dict) else None
        if not isinstance(macro_sources, list):
            macro_sources = macro.get("sources")
        if isinstance(macro_sources, list):
            sources = [source_root / str(source) for source in macro_sources]
        else:
            sources = [project.path / str(source) for source in design.get("rtl_list", [])]
    checked = [project.guard.resolve(source) for source in sources]
    if not any(
        path.suffix.lower() in {".v", ".sv"} and path.is_file() and _valid_rtl(path, top)
        for path in checked
    ):
        issues.append(f"{top} must declare the five mpc66-v1 signal ports")
    return {"valid": not issues, "interface": "mpc66-v1", "top": top, "issues": issues}
