"""Strict matching within two bounded STA previews, scoped by the caller's comparison."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import chain

from chipcompiler.analysis.quality.reader import label
from chipcompiler.utility.json import JsonObject, finite_number

# Path IDs are local to a run. Do not join solely by ID or by slack rank.
_PAIR_FIELDS = (
    "corner",
    "analysisType",
    "checkType",
    "pathGroup",
    "kind",
    "launchClock",
    "captureClock",
    "startPoint",
    "endPoint",
)


def by_slack(path: dict) -> tuple:
    return path["slackNs"], path["analysisType"], path["corner"], path["id"]


def _key(path: dict) -> tuple[str, str]:
    return path["corner"], path["id"]


def examples(
    paths: list[dict], limit: int, matches: Iterable[tuple[dict, dict]] = ()
) -> list[dict]:
    """Preserve worst setup and hold plus each side's worst comparable examples."""
    preferred: dict[tuple[str, str], dict] = {}
    for path in paths:
        preferred.setdefault((path["analysisType"], "worst"), path)
    for path, delta in sorted(matches, key=lambda pair: by_slack(pair[0])):
        preferred.setdefault((path["analysisType"], delta["relation"]), path)
    selected = {_key(p): p for p in chain(preferred.values(), paths[:limit])}
    return sorted(list(selected.values())[:limit], key=by_slack)


def _arc_sequence(stages: list[dict]) -> bytes | None:
    """Fingerprint comparable arcs without keeping detailed netlists in memory."""
    if not stages:
        return None
    sequence = []
    for stage in stages:
        fields = tuple(stage.get(k) for k in ("kind", "pin", "transition"))
        if fields[0] not in ("point", "cell_arc", "net_arc"):
            return None
        if any(not isinstance(value, str) or not value for value in fields):
            return None
        sequence.append(fields)
    if all(row[0] == "point" for row in sequence):
        return None
    return hashlib.sha256(json.dumps(sequence, separators=(",", ":")).encode()).digest()


@dataclass(frozen=True)
class Example:
    path: dict
    arcs: bytes | None

    def difference(self, baseline: "Example") -> dict | None:
        same_arcs = self.arcs is not None and self.arcs == baseline.arcs

        def delta(key: str) -> float | None:
            before, after = baseline.path[key], self.path[key]
            if before is None or after is None:
                return None
            return finite_number(after - before)

        slack = delta("slackNs")
        if slack is None:
            return None
        return {
            "currentId": self.path["id"],
            "baselineId": baseline.path["id"],
            "corner": self.path["corner"],
            "analysisType": self.path["analysisType"],
            "relation": "same_arcs" if same_arcs else "same_endpoints",
            "currentSlackNs": self.path["slackNs"],
            "baselineSlackNs": baseline.path["slackNs"],
            "deltaNs": slack,
            "arrivalDeltaNs": delta("arrivalNs"),
            "requiredDeltaNs": delta("requiredNs"),
            "cellDeltaNs": delta("cellDelayNs") if same_arcs else None,
            "netDeltaNs": delta("netDelayNs") if same_arcs else None,
            "clockDeltaNs": delta("clockDeltaNs"),
            "cpprDeltaNs": delta("cpprNs"),
        }


@dataclass
class PathIndex:
    groups: dict[tuple, list[Example]] = field(default_factory=lambda: defaultdict(list))

    def add(self, path: dict, raw: JsonObject, source: JsonObject) -> None:
        mode = None
        if "mode" in raw or "mode" in source:
            mode = label(raw.get("mode", source.get("mode")))
            if not mode or source.get("mode", mode) != mode:
                return
        key = (mode, *(path[k] for k in _PAIR_FIELDS))
        self.groups[key].append(Example(path, _arc_sequence(raw["stages"])))

    def compare(self, other: "PathIndex", current: dict, baseline: dict) -> tuple[list[dict], dict]:
        """Count every matched sample but send details only for the displayed paths."""
        result = {
            "status": "unavailable",
            "currentSamples": 0,
            "baselineSamples": 0,
            "matched": 0,
            "ambiguous": 0,
            "unmatched": 0,
            "truncated": False,
            "paths": [],
        }
        statuses = {current["status"], baseline["status"]}
        if (
            not statuses <= {"available", "partial"}
            or current["constraints"]["status"] != "available"
            or current["constraints"] != baseline["constraints"]
            or not current["paths"]
            or not baseline["paths"]
        ):
            return current["paths"], result
        matches = {}
        ambiguous = 0
        for key, samples in self.groups.items():
            references = other.groups.get(key)
            if not references:
                continue
            if len(samples) != 1 or len(references) != 1:
                ambiguous += len(samples)
                continue
            difference = samples[0].difference(references[0])
            if difference:
                path = samples[0].path
                matches[_key(path)] = path, difference

        visible = examples(current["paths"], len(current["paths"]), matches.values())
        paths = [matches[_key(p)][1] for p in visible if _key(p) in matches]
        total = current["pathPreview"]["total"]
        return visible, {
            "status": "partial" if "partial" in statuses else "available",
            "currentSamples": total,
            "baselineSamples": baseline["pathPreview"]["total"],
            "matched": len(matches),
            "ambiguous": ambiguous,
            "unmatched": total - len(matches) - ambiguous,
            "truncated": len(matches) > len(paths),
            "paths": paths,
        }
