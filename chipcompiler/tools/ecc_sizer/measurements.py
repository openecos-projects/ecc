"""Read only reports rewritten by the first successful Sizer pass."""

import re
from pathlib import Path

from chipcompiler.data import EccStep

_FILES = ("before_tran.csv", "after_tran.csv")
_HOLD = re.compile(rb"\[INFO RSZ-0032\] Inserted (\d+) hold buffers?\.")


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
        self.values: dict = {}

    def collect_slew(self) -> None:
        try:
            root = self.step.directory
            if not root or not self.directory.resolve().is_relative_to(root.resolve() / "data"):
                return
            for name, stamp in zip(_FILES, self.stamps, strict=True):
                path = self.directory / name
                current = _file_stamp(path)
                if current and current != stamp:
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
                    stream.seek(self.log_before[2])
                matches = [match[1] for line in stream if (match := _HOLD.fullmatch(line.strip()))]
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
