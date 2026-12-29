"""Display-safe evidence for one project tuning decision.

Keep the lower priority options as traceable observations. Only the separate
selection may be used to prefill a parameter preview.
"""

import re
from dataclasses import dataclass
from typing import Literal

from ..comparison.experiments import addresses_goal, observations, safe_scalar

Source = Literal["project", "benchmark", "qor", "default"]
_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+@-]{0,127}")


def same(left: object, right: object) -> bool:
    """Python considers True equal to 1. A config switch and a count differ."""
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def allowed(record: dict, value: object) -> bool:
    if (
        not record
        or record["outputOnly"]
        or record.get("support", {}).get("recommendable") is False
        or safe_scalar(value) is None
    ):
        return False
    if isinstance(value, str):
        return value in record.get("choices", ()) or value in (
            record.get("default"),
            record.get("current"),
            record.get("config"),
        )
    return True


@dataclass(frozen=True)
class Option:
    source: Source
    key: str
    value: object
    workspace: str | None = None
    origin: str | None = None
    samples: int | None = None
    rejected: str | None = None

    def matches(self, other: "Option") -> bool:
        return self.key == other.key and same(self.value, other.value)

    def select(self, record: dict) -> dict:
        return {
            "source": self.source,
            "workspaceId": self.workspace,
            "key": self.key,
            "from": record["current"],
            "to": self.value,
        }

    def _explain(self, winner: "Option | None") -> tuple[str, str]:
        if self.rejected:
            return "deferred", self.rejected
        if self is winner:
            if self.source == "project":
                return "supports", "agrees_with_selection"
            return "reference", "benchmark_matched"
        if winner and winner.key == self.key:
            if self.matches(winner):
                return "supports", "agrees_with_selection"
            preferred = "project_preferred" if winner.source == "project" else "benchmark_preferred"
            return "conflict", preferred
        if winner:
            return "deferred", "lower_priority"
        if self.source == "project":
            return "reference", "project_alternatives"
        return "reference", f"{self.source}_reference"

    def reference(self, winner: "Option | None") -> dict:
        disposition, reason = self._explain(winner)
        return {
            "source": self.source,
            "key": self.key,
            "value": self.value,
            "workspaceId": self.workspace,
            "origin": self.origin,
            "samples": self.samples,
            "disposition": disposition,
            "reason": reason,
        }


def hints(source: Literal["qor", "benchmark"], rows: list[dict], records: dict) -> list[Option]:
    """Limit optional evidence to current parameter catalog identifiers and scalars."""
    result: list[Option] = []
    for row in rows:
        key = row["key"]
        origin = row.get("origin")
        if origin is not None and (
            not isinstance(origin, str) or ".." in origin or not _TOKEN.fullmatch(origin)
        ):
            continue
        if source == "benchmark" and (
            not origin or type(row.get("samples")) is not int or row["samples"] <= 0
        ):
            continue
        if allowed(records.get(key, {}), row["value"]):
            option = Option(source, key, row["value"], origin=origin, samples=row.get("samples"))
            if option not in result:
                result.append(option)
    return result


def project_options(
    sample: dict, peers: list[dict], comparison: dict, records: dict
) -> list[Option]:
    """Keep failed single-change controls visible even when no trial wins.

    A missing metric, unrelated project or inherited duplicate cannot serve
    as a counterexample to a proposed change.
    """
    if not comparison["objectives"]:
        return []
    points = {p["workspaceId"]: p for p in comparison["points"]}
    active = points[sample["workspaceId"]]
    result = []
    groups = observations(sample, peers, points)
    for group in groups.values():
        for point, change in group:
            knob, value = change["key"], change["current"]
            if not allowed(records.get(knob, {}), value):
                continue
            reason = None
            if "constraint_failed" in point["reasons"]:
                reason = "constraint_failed"
            elif {"gate_blocked", "delivery_blocked"}.intersection(point["reasons"]):
                reason = "gate_blocked"
            elif point["status"] == "excluded":
                continue
            elif not addresses_goal(active, point, comparison["objectives"]):
                reason = "no_improvement"
            result.append(
                Option("project", knob, value, point["workspaceId"], samples=1, rejected=reason)
            )
    return sorted(result, key=lambda item: item.workspace or "")


def defaults(options: list[Option], findings: list[dict], records: dict) -> list[Option]:
    """Only show relevant defaults. Never turn a template value into a trial."""
    keys = dict.fromkeys(
        [option.key for option in options]
        + [key for finding in findings for key in finding["relatedKeys"]]
    )
    result = []
    for key in keys:
        record = records.get(key, {})
        value = record.get("default")
        if allowed(record, value):
            reason = "same_value" if same(value, record.get("current")) else None
            result.append(Option("default", key, value, rejected=reason))
    return result
