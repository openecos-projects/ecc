"""Shared diagnostic records and the structured exception carried by step responses."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict


class Confidence(StrEnum):
    CONFIRMED = "confirmed"
    LIKELY = "likely"
    UNKNOWN = "unknown"


class DiagnosticSeverity(StrEnum):
    BLOCKER = "blocker"
    WARNING = "warning"
    NOTICE = "notice"


class ActionTier(StrEnum):
    AUTO = "auto"
    GUIDED = "guided"
    DECISION = "decision"


class RemediationAction(TypedDict):
    id: str
    tier: str
    label_key: str
    label_fallback: str
    ui_target: NotRequired[str]
    params: NotRequired[dict[str, object]]
    cli_command: NotRequired[str]
    invalidates_steps: NotRequired[list[str]]
    rerun_from_step: NotRequired[str]
    prefer_fork: NotRequired[bool]


class DiagnosticEvidence(TypedDict):
    type: Literal["log", "checklist", "artifact", "config", "telemetry"]
    path: NotRequired[str]
    line: NotRequired[int]
    level: NotRequired[str]
    text: NotRequired[str]
    item: NotRequired[str]


class DiagnosticRecord(TypedDict):
    schema_version: Literal[1]
    id: str
    scope: Literal["project", "workspace", "step", "environment"]
    severity: str
    confidence: str
    kind: str
    code: str
    substage: NotRequired[str]
    cause_step: NotRequired[str]
    blocked_steps: NotRequired[list[str]]
    affected_steps: NotRequired[list[str]]
    recovery_start_step: NotRequired[str]
    summary: str
    hint: NotRequired[str]
    facts: NotRequired[dict[str, object]]
    evidence: NotRequired[list[DiagnosticEvidence]]
    actions: NotRequired[list[RemediationAction]]
    fingerprint: str


def diagnostic_fingerprint(*parts: object) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def make_action(
    id: str,
    label_fallback: str,
    *,
    tier: ActionTier = ActionTier.GUIDED,
    label_key: str = "",
    ui_target: str = "",
    params: dict[str, object] | None = None,
    cli_command: str = "",
    invalidates_steps: list[str] | None = None,
    rerun_from_step: str = "",
    prefer_fork: bool | None = None,
) -> RemediationAction:
    action: RemediationAction = {
        "id": id,
        "tier": tier,
        "label_key": label_key or f"diagnostic.action.{id}",
        "label_fallback": label_fallback,
    }
    if ui_target:
        action["ui_target"] = ui_target
    if params:
        action["params"] = params
    if cli_command:
        action["cli_command"] = cli_command
    if invalidates_steps:
        action["invalidates_steps"] = invalidates_steps
    if rerun_from_step:
        action["rerun_from_step"] = rerun_from_step
    if prefer_fork is not None:
        action["prefer_fork"] = prefer_fork
    return action


@dataclass(frozen=True)
class StructuredStepError:
    code: str
    message: str
    kind: str = "input_error"
    substage: str = ""
    hint: str = ""
    confidence: str = "confirmed"
    facts: dict[str, object] | None = None
    actions: list[RemediationAction] | None = None

    def to_dict(self) -> dict[str, object]:
        return {key: value for key, value in asdict(self).items() if value}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "StructuredStepError":
        def text(key: str, default: str = "") -> str:
            value = data.get(key, default)
            if not isinstance(value, str):
                raise ValueError(f"structured_error.{key} must be a string")
            return value

        code, message = text("code"), text("message")
        if not code or not message:
            raise ValueError("structured_error requires a code and message")
        facts, actions = data.get("facts"), data.get("actions")
        if facts is not None and not isinstance(facts, dict):
            raise ValueError("structured_error.facts must be an object")
        if actions is not None and not (
            isinstance(actions, list)
            and all(
                isinstance(a, dict)
                and all(isinstance(a.get(k), str) for k in RemediationAction.__required_keys__)
                for a in actions
            )
        ):
            raise ValueError("invalid structured_error.actions")
        return cls(
            code,
            message,
            text("kind", "input_error"),
            text("substage"),
            text("hint"),
            Confidence(text("confidence", "confirmed")),
            facts,
            actions,
        )


class StepDiagnosticError(RuntimeError):
    def __init__(self, error: StructuredStepError):
        super().__init__(error.message)
        self.error = error
