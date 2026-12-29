"""Coalesce checker failures only when evidence identifies the same producer input."""

from .findings import finding
from .model import ActionTier, DiagnosticRecord, make_action

CHECKERS = {"drc", "lvs", "sta", "rcx", "power_analysis", "antenna_check", "post_route_lec"}
UPSTREAM = {"step.upstream_artifact_missing", "step.upstream_invalid", "sta.spef_missing"}
GENERIC = {"step.failed", "step.tool_error", "step.outputs_missing", "step.input_missing"}


def checker_roots(records: list[DiagnosticRecord]) -> list[DiagnosticRecord]:
    roots: dict[tuple[str, str, str], DiagnosticRecord] = {}
    others = []
    for record in records:
        facts = record.get("facts", {})
        step = record.get("cause_step", "")
        code = record["code"]
        producer = facts.get("producer") or step
        consumers = record.get("blocked_steps", [])
        if code in UPSTREAM | {"step.input_missing"} and facts.get("producer") and step in CHECKERS:
            consumers = [step]
        if (
            code not in UPSTREAM | {"step.input_missing"}
            or not isinstance(producer, str)
            or not consumers
            or not set(consumers) <= CHECKERS
            or producer in consumers
        ):
            others.append(record)
            continue
        artifact = str(facts.get("path") or facts.get("missing_input") or facts.get("input") or "")
        key = (
            producer,
            artifact,
            "invalid"
            if code.endswith("_invalid") or facts.get("artifact_status") == "invalid"
            else "missing",
        )
        if key not in roots:
            status = key[-1]
            roots[key] = finding(
                "step.upstream_invalid"
                if status == "invalid"
                else "step.upstream_artifact_missing",
                f"{producer} output {artifact} is {status}.",
                step=producer,
                scope="step",
                facts=dict(facts),
                actions=[
                    make_action(
                        "rerun_step",
                        f"Recheck {producer}",
                        tier=ActionTier.AUTO,
                        ui_target="step_config",
                        rerun_from_step=producer,
                        cli_command=f"ecc run --only {producer}",
                        params={"step": producer},
                    )
                ],
            )
        blocked = roots[key].setdefault("blocked_steps", [])
        blocked.extend(name for name in consumers if name not in blocked)
    covered = {step for root in roots.values() for step in root.get("blocked_steps", [])}
    return [
        *roots.values(),
        *(r for r in others if not (r.get("cause_step") in covered and r["code"] in GENERIC)),
    ]
