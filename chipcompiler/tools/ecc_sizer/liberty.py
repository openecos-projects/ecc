"""Complete the Sizer MIN scene for ICS55 v2 dual-supply IO libraries."""

import re
from decimal import Decimal
from pathlib import Path

from chipcompiler.data.pdk.model import PDK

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
            f"Sizer hold found {len(matches)} matching FF IO libraries for {source} "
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
                f"Cannot infer a unique Sizer hold FF corner for {source}. "
                "Configure the IO model in sta.liberty MIN path."
            )
        core, temp = next(iter(corners))
        base.append(_matching_fast_view(source, view, core, temp))
        covered.add(view["family"])
    return base + early
