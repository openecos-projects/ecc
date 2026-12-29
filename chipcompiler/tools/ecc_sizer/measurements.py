"""Read Sizer reports and OpenSTA summaries for individual passes."""

import math
import re
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep

_FILES = ("before_tran.csv", "after_tran.csv")
_HOLD = re.compile(rb"\[INFO RSZ-0032\] Inserted (\d+) hold buffers?\.")
_SLEW = re.compile(rb"max_slew_violations\s+(\d+)\s+worst_slew_slack\s+(\S+)")
_CAP = re.compile(rb"max_cap_violations\s+(\d+)\s+worst_cap_slack\s+(\S+)")
_DUAL_CORNER = re.compile(
    rb"dual_corner_slack\s+typ_setup_wns=(\S+)\s+ns\s+min_hold_wns=(\S+)\s+ns"
)


@dataclass(frozen=True)
class DualCornerSlack:
    typ_setup_wns: float
    min_hold_wns: float


def parse_dual_corner_slack(
    log_path: str | Path, *, start_offset: int = 0
) -> DualCornerSlack | None:
    """Read the last dual-corner slack measurement in the current pass."""
    last = None
    try:
        with open(log_path, "rb") as stream:
            stream.seek(start_offset)
            for line in stream:
                if match := _DUAL_CORNER.fullmatch(line.strip()):
                    last = match
        if last is None:
            return None
        setup, hold = float(last[1]), float(last[2])
        if not math.isfinite(setup) or not math.isfinite(hold):
            return None
        return DualCornerSlack(setup, hold)
    except (OSError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class OpenStaDrvSummary:
    max_slew_violations: int
    worst_slew_slack: float
    max_cap_violations: int
    worst_cap_slack: float


def parse_opensta_drv_summary(
    log_path: str | Path, *, start_offset: int = 0, section: str = "Final"
) -> OpenStaDrvSummary | None:
    """Read the last matching summary after a byte offset, without mixing passes."""
    header = f"=== OpenSTA {section} Timing Summary ===".encode()
    in_section = False
    slew = cap = None
    try:
        with open(log_path, "rb") as stream:
            stream.seek(start_offset)
            for line in stream:
                line = line.strip()
                if line == header:
                    in_section = True
                    slew = cap = None
                elif line.startswith(b"==="):
                    in_section = False
                elif in_section:
                    slew = slew or _SLEW.fullmatch(line)
                    cap = cap or _CAP.fullmatch(line)
                    if slew and cap:
                        in_section = False
        if not slew or not cap:
            return None
        slew_slack, cap_slack = float(slew[2]), float(cap[2])
        if not math.isfinite(slew_slack) or not math.isfinite(cap_slack):
            return None
        return OpenStaDrvSummary(int(slew[1]), slew_slack, int(cap[1]), cap_slack)
    except (OSError, ValueError, OverflowError):
        return None


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _slew_count(path: Path) -> int | None:
    # Sizer::showAllSlew writes one primary line per violating pin, then
    # an optional driver description for input pins. This isn't a CSV table.
    with path.open() as stream:
        if stream.readline().strip() != "Cell name, Pin name, rtran, ftran, rslk, fslk":
            return None
        count = 0
        for line in stream:
            if not line.endswith("\n"):
                return None
            if line.startswith("Cell type: ") and " max tran vio: " in line:
                count += 1
            elif not (count and line.startswith("now cell type: ")):
                return None
    return count


class SizerReports:
    def __init__(self, step: EccStep, directory: Path):
        self.directory = directory
        self.step = step
        self.stamps = [_file_stamp(directory / name) for name in _FILES]
        self.log_before = _file_stamp(step.log.file) if step.log.file else None
        self.log_end: int | None = None
        self.values: dict = {}

    @property
    def log_offset(self) -> int:
        """Byte offset captured at the start of the current Sizer pass."""
        return self.log_before[2] if self.log_before else 0

    def mark_hold_start(self) -> None:
        path = self.step.log.file
        self.log_before = _file_stamp(path) if path else None
        self.log_end = None

    def collect_slew(self, *, update_before: bool = True) -> None:
        try:
            root = self.step.directory
            if not root or not self.directory.resolve().is_relative_to(root.resolve() / "data"):
                return
            for index, name in enumerate(_FILES):
                path = self.directory / name
                current = _file_stamp(path)
                if not current or current == self.stamps[index]:
                    continue
                self.stamps[index] = current
                if not update_before and name == "before_tran.csv":
                    continue
                measured = _slew_count(path)
                if measured is not None:
                    self.values[name.split("_")[0] + "_slew_violating_pins"] = measured
        except (OSError, RuntimeError, ValueError):
            return

    def collect_hold(self) -> None:
        path = self.step.log.file
        root = self.step.directory
        try:
            if not path or not root or not path.resolve().is_relative_to(root.resolve() / "log"):
                return
            current = _file_stamp(path)
            if not current:
                return
            with path.open("rb") as stream:
                if self.log_before:
                    if self.log_before[0] != current[0] or current[2] < self.log_before[2]:
                        return
                    stream.seek(self.log_offset)
                matches = []
                while self.log_end is None or stream.tell() < self.log_end:
                    line = stream.readline()
                    if not line:
                        break
                    if match := _HOLD.fullmatch(line.strip()):
                        matches.append(match[1])
            if len(matches) == 1:
                self.values["hold_buffers_inserted"] = int(matches[0])
        except (OSError, RuntimeError, ValueError):
            return

    def publish(self) -> None:
        from chipcompiler.tools.ecc.metrics import save_step_feature_facts

        path = self.step.feature.step
        root = self.step.directory
        try:
            if path and root and path.resolve().is_relative_to(root.resolve() / "feature"):
                save_step_feature_facts(
                    self.step,
                    "sizer",
                    {"scope": "optimizer_before_final_legalization", **self.values},
                )
        except (OSError, RuntimeError, ValueError):
            return
