"""Extract modeling limitations from native single- and multi-corner logs."""

import re
from collections.abc import Iterator

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.utility.path import path_is_within

_INCOMPLETE = re.compile(r"Incomplete SPEF connectivity on (.+?):\s", re.I)
_FALLBACK = re.compile(r"(?:fallback.*zero[- ]delay|zero[- ]delay fallback)", re.I)
_POWER = re.compile(r"(?:missing|no) (?:state function|power model)", re.I)


def _lines(step: EccStep, pattern: str) -> Iterator[str]:
    directory = step.log.dir
    if not directory or not step.directory or not path_is_within(directory, step.directory):
        return
    paths = set(directory.glob(pattern))
    if step.log.file:
        paths.add(step.log.file)
    for path in sorted(paths):
        if path.is_file() and path_is_within(path, directory):
            with path.open(encoding="utf-8", errors="replace") as stream:
                yield from stream


def sta_warnings(step: EccStep) -> dict:
    nets = set()
    fallbacks = 0
    for line in _lines(step, "sta-corner-*.log"):
        if match := _INCOMPLETE.search(line):
            nets.add(match[1])
        if _FALLBACK.search(line):
            fallbacks += 1
    return {"incomplete_spef_net_count": len(nets), "zero_delay_fallback_count": fallbacks}


def power_warnings(step: EccStep) -> dict:
    count = 0
    examples: list[str] = []
    for line in _lines(step, "pw-corner-*.log"):
        if _POWER.search(line):
            count += 1
            example = line.strip()[-300:]
            if len(examples) < 5 and example not in examples:
                examples.append(example)
    return {"count": count, "examples": examples}
