"""Complete the PlaceOpt MIN scene for ICS55 v2 dual-supply IO libraries."""

import hashlib
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from chipcompiler.data.pdk.model import PDK
from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.tool.sizer_rc import (
    hold_rc_mode,
    placement_wire_rc,
    validate_global_routing_rc,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility.json import json_read_strict

_IO = re.compile(
    r"(?P<family>.+)_(?P<process>tt|ss|ff)_v(?P<core>\d+p\d+)_v(?P<io>\d+p\d+)"
    r"_(?P<temp>m?\d+)c_nldm\.lib"
)
_FAST_CELL = re.compile(r"_ff_v(?P<core>\d+p\d+)_(?P<temp>-?\d+)c_basic_nldm\.lib$")


def _volts(token: str) -> Decimal:
    return Decimal(token.replace("p", "."))


def _matching_fast_view(source: Path, view: re.Match[str], core: Decimal, temp: int) -> Path:
    # The two rails scale together across ICS55 v2 corners. Compare ratios
    # exactly to distinguish IO voltage domains sharing the same core rail.
    matches = []
    for path in source.parent.glob("*.lib"):
        candidate = _IO.fullmatch(path.name)
        if not candidate or candidate["process"] != "ff" or candidate["family"] != view["family"]:
            continue
        if (
            int(candidate["temp"].replace("m", "-")) == temp
            and _volts(candidate["core"]) == core
            and _volts(candidate["io"]) * _volts(view["core"]) == _volts(view["io"]) * core
            and path.is_file()
        ):
            matches.append(path)
    if len(matches) != 1:
        raise ValueError(
            f"PlaceOpt hold found {len(matches)} matching FF IO libraries for {source} "
            f"at {core} V core, {temp} C. Configure the IO model in sta.liberty MIN path."
        )
    return matches[0]


def hold_libraries(pdk: PDK, group: dict) -> list[Path]:
    """Respect the selected STA group and load explicit early models last."""
    base = [Path(path) for path in group["path"]]
    early = [Path(path) for path in group.get("min_path", [])]
    if pdk.config_variant != "ics55-v2":
        return base + early

    covered = {m["family"] for p in base + early if (m := _IO.fullmatch(p.name))}
    corners = {
        (_volts(m["core"]), int(m["temp"])) for p in base if (m := _FAST_CELL.search(p.name))
    }
    for source in pdk.libs:
        view = _IO.fullmatch(source.name)
        if not view or view["family"] in covered:
            continue
        if len(corners) != 1:
            raise ValueError(
                f"Cannot infer a unique PlaceOpt hold FF corner for {source}. "
                "Configure the IO model in sta.liberty MIN path."
            )
        core, temp = next(iter(corners))
        base.append(_matching_fast_view(source, view, core, temp))
        covered.add(view["family"])
    return base + early


@dataclass(frozen=True)
class ScenarioInputs:
    setup_libs: tuple[Path, ...] = ()
    min_libs: tuple[Path, ...] = ()
    sdc_path: Path | None = None
    late_captbl: Path | None = None
    early_captbl: Path | None = None
    early_res_captbl: Path | None = None
    late_temp_c: float | None = None
    early_temp_c: float | None = None
    dont_use: tuple[str, ...] = ()
    vt_suffixes: tuple[str, ...] = ()
    hold_margin_ns: float = 0.1
    rc_provenance: dict[str, Any] = field(default_factory=dict)


def optimization_baseline(workspace: Workspace) -> dict[str, Any]:
    path = workspace.config.get("optimization")
    if not path or not path.is_file():
        path = workspace.config.get("sizer")
    return json_read_strict(path) if path else {}


def _liberty_groups(workspace: Workspace) -> list[dict]:
    path = workspace.config.get(StepEnum.STA.value)
    return json_read_strict(path).get("liberty", []) if path and path.is_file() else []


def _min_libs(workspace: Workspace, groups: list[dict], config: dict) -> list[Path]:
    if not any(group["corner"] == "MIN" for group in groups):
        return []
    hold = config.get("hold_stage", config)
    if not isinstance(hold, dict):
        raise ValueError("optimization hold_stage must be an object")
    if hold_rc_mode(hold) == "global_routing":
        rc = hold.get("global_routing_rc")
        scenario = validate_global_routing_rc(rc, stage="hold_stage")[0] if rc else ""
    else:
        wire = placement_wire_rc(hold)
        scenario = wire[0] if wire else ""
    group = select_liberty_group(groups, "MIN", scenario.partition("/")[2])
    if group is None:
        raise ValueError(f"No STA Liberty group for PlaceOpt hold corner {scenario or 'MIN'}")
    paths = hold_libraries(workspace.pdk, group)
    require_installed_liberty(paths)
    return paths


def min_corner_libs(workspace: Workspace) -> list[Path]:
    return _min_libs(workspace, _liberty_groups(workspace), optimization_baseline(workspace))


def _table(root: Path | None, value: str | None, corner: str, *, auto: bool) -> Path | None:
    if value:
        path = Path(value)
        if not path.is_absolute():
            if root is None:
                raise ValueError(f"Relative CapTable {value} requires a PDK root")
            path = root / path
        return path.resolve(strict=True)
    if root and auto:
        path = root / "techfile" / "preRoute" / f"ICsprout55_{corner}.captab"
        if path.is_file():
            return path.resolve()
    return None


def _provenance(path: Path | None, mode: str) -> dict[str, str]:
    if not path:
        return {"mode": "lef_rc"}
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"mode": mode, "path": str(path), "sha256": digest}


def build_scenario_inputs(
    workspace: Workspace, step: EccStep, optimization: dict[str, Any] | None = None
) -> ScenarioInputs:
    config = optimization if optimization is not None else optimization_baseline(workspace)
    native = config | config.get("placeopt", {})
    groups = _liberty_groups(workspace)
    corner = config.get("setup_stage", {}).get("global_routing_rc", {}).get("corner", "")
    setup = select_liberty_group(groups, "MAX", corner.partition("/")[2])
    libs = tuple(Path(p) for p in setup["path"]) if setup else tuple(workspace.pdk.libs)
    if setup and workspace.pdk.config_variant == "ics55-v2":
        # The PDK can supply additional IO families absent from the MAX cell group.
        families = {m["family"] for p in libs if (m := _IO.fullmatch(p.name))}
        libs += tuple(
            p
            for p in workspace.pdk.libs
            if (m := _IO.fullmatch(p.name)) and m["family"] not in families
        )
    require_installed_liberty(libs)
    root = workspace.pdk.root
    auto = native.get("auto_captbl", False)
    late = _table(root, native.get("captbl"), "Cworst", auto=auto)
    if native.get("early_captbl") and native.get("early_res_captbl"):
        raise ValueError("Choose one of early_captbl and early_res_captbl")
    early_mode = native.get("early_mode", "early_res_captbl")
    for key in ("early_captbl", "early_res_captbl"):
        if native.get(key):
            early_mode = key
    if early_mode not in ("early_captbl", "early_res_captbl"):
        raise ValueError("Invalid PlaceOpt early_mode")
    early = _table(root, native.get(early_mode), "Cbest", auto=auto)
    if auto and not native.get("allow_rc_fallback") and (not late or not early):
        raise ValueError(
            "Missing Cworst or Cbest CapTable under techfile/preRoute. "
            "Install the PDK tables or explicitly set placeopt.allow_rc_fallback."
        )
    margin = float(
        native.get("hold_margin_ns", config.get("hold_stage", {}).get("hold_margin", 0.1))
    )
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("PlaceOpt hold margin must be finite and nonnegative")
    sdc = workspace.pdk.sdc
    if sdc:
        from chipcompiler.tools.ecc.execution.constraints import step_tcl_path

        sdc = step_tcl_path(workspace, step)
    return ScenarioInputs(
        setup_libs=libs,
        min_libs=tuple(_min_libs(workspace, groups, config)),
        sdc_path=sdc,
        late_captbl=late,
        early_captbl=early if early_mode == "early_captbl" else None,
        early_res_captbl=early if early_mode == "early_res_captbl" else None,
        late_temp_c=native.get("late_temp_c", 125.0 if late and auto else None),
        early_temp_c=native.get("early_temp_c", -40.0 if early and auto else None),
        dont_use=tuple(dict.fromkeys([*workspace.pdk.dont_use, *native.get("dont_use", [])])),
        vt_suffixes=tuple(config.get("vt_suffixes", [])),
        hold_margin_ns=margin,
        rc_provenance={
            "late": _provenance(late, "captbl"),
            "early": _provenance(early, early_mode),
            "allow_rc_fallback": native.get("allow_rc_fallback", False),
        },
    )
