"""Interpret a SIGKILL using the measured memory pressure and isolation booleans of this attempt."""

from collections.abc import Mapping


def classify_kill_oom(
    resource_observation: Mapping[str, object] | None,
) -> tuple[str, str, dict[str, object]]:
    """Classify a SIGKILL using three orthogonal isolation booleans (v3.0 §1.1):

    - ``process_tree_isolated``: process tree belongs exclusively to this attempt
    - ``resource_domain_exclusive``: cgroup/container memory domain belongs exclusively to this
      attempt
    - ``victim_identity_verified``: kernel/runtime explicitly identified this attempt's PID as the
      OOM victim

    Only confirms ``resource.oom_killed`` when OOM evidence is positive AND
    (``resource_domain_exclusive`` OR ``victim_identity_verified``) AND
    ``evidence_complete`` is not False.
    """
    observed = resource_observation or {}
    facts: dict[str, object] = {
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

    for flag in (
        "process_tree_isolated",
        "resource_domain_exclusive",
        "victim_identity_verified",
        "docker_oom_killed",
        "evidence_complete",
    ):
        if isinstance(observed.get(flag), bool):
            facts[flag] = observed[flag]

    evidence_complete = observed.get("evidence_complete") is True
    resource_domain_exclusive = observed.get("resource_domain_exclusive") is True
    victim_identity_verified = observed.get("victim_identity_verified") is True
    docker_oom_killed = observed.get("docker_oom_killed") is True

    raw_oom_delta = observed.get("oom_kill_delta")
    oom_kill_delta = (
        raw_oom_delta
        if isinstance(raw_oom_delta, int)
        and not isinstance(raw_oom_delta, bool)
        and raw_oom_delta >= 0
        else 0
    )
    has_oom_signal = (oom_kill_delta > 0) or (docker_oom_killed and resource_domain_exclusive)

    if (
        has_oom_signal
        and evidence_complete
        and (resource_domain_exclusive or victim_identity_verified)
    ):
        return "resource.oom_killed", "confirmed", dict(facts)

    peak = facts.get("peak_rss_mb", 0)
    available = facts.get("mem_available_mb_at_exit")
    if (
        isinstance(peak, (int, float))
        and peak >= 256
        and isinstance(available, (int, float))
        and available < max(256, peak * 0.05)
    ):
        return "step.killed", "likely", dict(facts)
    return "step.killed", "unknown", dict(facts)
