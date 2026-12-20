"""Parse STA summary metrics from a single scenario."""

from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility import json_read
from chipcompiler.utility.json import finite_number


@dataclass(frozen=True)
class StaQorSummary:
    corner: str
    path: Path
    setup_wns: float
    setup_tns: float
    setup_nvp: int
    frequency_mhz: float | None
    hold_wns: float | None
    hold_tns: float | None
    hold_nvp: int | None
    # Design-rule violation counts (max_transition / max_capacitance /
    # max_fanout) from ``design_statistics``; None when the corner does not
    # report them, which must never be read as "no violations".
    max_transition_violations: int | None = None
    max_capacitance_violations: int | None = None
    max_fanout_violations: int | None = None


def _nonnegative_int(value) -> int | None:
    number = finite_number(value)
    if number is None or number < 0:
        return None
    # JSON writers may emit counts as 3.0; only integral values are counts.
    if isinstance(number, float) and not number.is_integer():
        return None
    return int(number)


def read_sta_qor_summary(
    corner: str, path: Path, *, require_hold: bool = True
) -> StaQorSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    data = json_read(path)
    if not isinstance(data, dict) or not isinstance(data.get("path_groups"), list):
        return None

    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    setup = summary.get("setup")
    hold = summary.get("hold")
    if not isinstance(setup, dict):
        return None

    setup_wns = finite_number(setup.get("wns"))
    setup_tns = finite_number(setup.get("tns"))
    setup_nvp = _nonnegative_int(setup.get("nvp"))
    frequency_mhz = finite_number(setup.get("frequency_mhz"))
    hold_wns = finite_number(hold.get("wns")) if isinstance(hold, dict) else None
    hold_tns = finite_number(hold.get("tns")) if isinstance(hold, dict) else None
    hold_nvp = _nonnegative_int(hold.get("nvp")) if isinstance(hold, dict) else None
    design_statistics = data.get("design_statistics")
    if not isinstance(design_statistics, dict):
        design_statistics = {}
    if (
        setup_wns is None
        or setup_tns is None
        or setup_nvp is None
        or (require_hold and (frequency_mhz is None or frequency_mhz <= 0))
        or (require_hold and (hold_wns is None or hold_tns is None or hold_nvp is None))
    ):
        return None

    return StaQorSummary(
        corner=corner,
        path=path,
        setup_wns=setup_wns,
        setup_tns=setup_tns,
        setup_nvp=setup_nvp,
        frequency_mhz=frequency_mhz,
        hold_wns=hold_wns,
        hold_tns=hold_tns,
        hold_nvp=hold_nvp,
        max_transition_violations=_nonnegative_int(design_statistics.get("tran")),
        max_capacitance_violations=_nonnegative_int(design_statistics.get("cap")),
        max_fanout_violations=_nonnegative_int(design_statistics.get("fanout")),
    )
