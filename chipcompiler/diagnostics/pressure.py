"""Interpret a SIGKILL using the measured memory pressure of this attempt."""

from collections.abc import Mapping


def classify_kill_oom(
    resource_observation: Mapping[str, object] | None,
) -> tuple[str, str, dict[str, object]]:
    observed = resource_observation or {}
    facts = {
        key: value
        for key in ("oom_kill_delta", "oom_event_delta", "mem_available_mb_at_exit", "peak_rss_mb")
        if not isinstance(value := observed.get(key), bool)
        and isinstance(value, (float, int))
        and value >= 0
    }
    rss_bytes = observed.get("peak_rss_bytes")
    if (
        "peak_rss_mb" not in facts
        and not isinstance(rss_bytes, bool)
        and isinstance(rss_bytes, int)
        and rss_bytes >= 0
    ):
        facts["peak_rss_mb"] = rss_bytes / 1024**2
    if facts.get("oom_kill_delta", 0) > 0:
        return "resource.oom_killed", "confirmed", dict(facts)
    peak = facts.get("peak_rss_mb", 0)
    available = facts.get("mem_available_mb_at_exit")
    if peak >= 256 and available is not None and available < max(256, peak * 0.05):
        return "step.killed", "likely", dict(facts)
    return "step.killed", "unknown", dict(facts)
