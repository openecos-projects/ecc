"""L2 session schema and shared parameter-space limits."""

from ecc_agent.policy import PolicyTier
from ecc_agent.tools.contract import STRING, tool

TARGETS = {
    "targetFrequencyMhz": "frequencyMhz",
    "minSetupWnsNs": "setupWnsNs",
    "minHoldWnsNs": "holdWnsNs",
    "maxDieAreaUm2": "dieAreaUm2",
    "maxDrcCount": "drcCount",
    "maxPowerMw": "powerMw",
    "maxIrDropMv": "irDropMv",
}
BUDGET = {
    "maxRounds": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
    "candidatesPerRound": {"type": "integer", "minimum": 1, "maximum": 4, "default": 2},
    "stagnationLimit": {"type": "integer", "minimum": 0, "maximum": 5, "default": 2},
    "enableStagePruning": {"type": "boolean", "default": True},
    "maxWallSec": {"type": "integer", "minimum": 60, "maximum": 172800},
}
TUNE_SESSION = tool(
    "tune_session",
    "Start, inspect (status/list), or cancel isolated cand_l2_* parameter-only tuning. "
    "Reuse project specTargets, default to proxy sta, and confirm adoption with a human.",
    {
        "action": {"enum": ["start", "status", "list", "cancel"]},
        "projectId": {**STRING, "description": "Required in cloud mode."},
        "workspaceId": {**STRING, "description": "Source for start or optional list filter."},
        "sessionId": STRING,
        "plannerMode": {
            "enum": ["auto", "managed_llm", "deterministic", "step_approval"],
            "default": "auto",
        },
        "objective": {"enum": ["balanced", "timing", "area", "power"], "default": "balanced"},
        "from": {**STRING, "default": "synthesis", "maxLength": 64},
        "to": {**STRING, "default": "sta", "maxLength": 64},
        "targets": {
            "type": "object",
            "additionalProperties": False,
            "properties": {key: {"type": "number"} for key in TARGETS},
        },
        **BUDGET,
        "label": {**STRING, "maxLength": 80},
    },
    required=("action",),
    policy=PolicyTier.CANDIDATE,
)
TUNE_SESSION.input_schema["allOf"] = [
    {"if": {"properties": {"action": {"enum": actions}}}, "then": {"required": [key]}}
    for actions, key in [(["start"], "workspaceId"), (["status", "cancel"], "sessionId")]
]
