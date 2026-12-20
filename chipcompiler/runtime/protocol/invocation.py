"""Managed process inputs, outcome and tool-result structure."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CleanupBudget:
    tool_grace_sec: float = 5.0
    worker_grace_sec: float = 10.0
    ecc_grace_sec: float = 15.0
    container_grace_sec: float = 30.0

    def validate(self) -> None:
        if not (
            0
            < self.tool_grace_sec
            < self.worker_grace_sec
            < self.ecc_grace_sec
            < self.container_grace_sec
        ):
            raise ValueError(
                "Cleanup budgets must strictly satisfy tool < worker < ecc < container"
            )


@dataclass(frozen=True)
class InvocationSpec:
    argv: tuple[str, ...]
    cwd: Path
    step_id: str
    step_kind: str
    capability: str
    tool_id: str
    tool_version: str
    attempt_id: str
    invocation_id: str
    pass_id: str = "main"
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_sec: float | None = None
    cleanup_budget: CleanupBudget = field(default_factory=CleanupBudget)
    expects_tool_result_json: bool = False
    tool_result_path: Path | None = None
    log_dir: Path | None = None
    quarantine_dir: Path | None = None
    upstream_generation_ids: Mapping[str, str] = field(default_factory=dict)
    backend: str = "cpu"
    seed: int = 0
    threads: int = 1
    strict_core_policy: bool = False
    inherit_env: bool = True


@dataclass(frozen=True)
class InvocationReport:
    invocation_id: str
    attempt_id: str
    step_id: str
    tool_id: str
    tool_version: str
    raw_returncode: int | None
    signal_number: int | None
    signal_name: str | None
    timed_out: bool
    duration_sec: float
    stdout_log_path: Path
    stderr_log_path: Path
    termination_record_path: Path
    termination_record: dict[str, Any]
    tool_result: dict[str, Any] | None
    tool_result_status: str  # ok | failed | invalid | missing | not_expected
    raw_crash_fact: dict[str, Any] | None
    repro_manifest_path: Path | None

    def __bool__(self) -> bool:
        raise TypeError(
            "InvocationReport forbids implicit truthiness (SPI-05); "
            "inspect explicit status/termination fields."
        )


_TOOL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_TOOL_RESULT_KEYS = frozenset(
    {
        "schema_version",
        "attempt_id",
        "invocation_id",
        "tool_id",
        "tool_version",
        "pass_id",
        "backend",
        "phase",
        "solver_started",
        "status",
        "observations",
        "artifacts",
    }
)
_REQUIRED_TOOL_RESULT_KEYS = frozenset(
    {
        "schema_version",
        "attempt_id",
        "invocation_id",
        "tool_id",
        "status",
        "observations",
        "artifacts",
    }
)
_ALLOWED_OBS_KEYS = frozenset(
    {"rule_id", "rule_version", "substage", "iteration", "severity", "summary", "facts", "evidence"}
)
_ALLOWED_EV_KEYS = frozenset({"type", "output_id", "line", "text"})
_ALLOWED_ART_KEYS = frozenset({"role", "rel_path", "sha256"})


def _validate_tool_result_structure(data: dict[str, Any]) -> bool:
    """Zero-dependency pure-Python structural validator mirroring tool-result.v1.schema.json."""
    if not _REQUIRED_TOOL_RESULT_KEYS.issubset(data.keys()):
        return False
    if not set(data.keys()).issubset(_ALLOWED_TOOL_RESULT_KEYS):
        return False
    if type(data.get("schema_version")) is not int or data.get("schema_version") != 1:
        return False
    for req_str in ("attempt_id", "invocation_id"):
        v = data.get(req_str)
        if not isinstance(v, str) or not (1 <= len(v) <= 128):
            return False
    tool_id = data.get("tool_id")
    if not isinstance(tool_id, str) or not _TOOL_ID_RE.match(tool_id):
        return False
    if data.get("status") not in {"ok", "failed", "infeasible", "violated", "unsupported"}:
        return False
    if "tool_version" in data and (
        not isinstance(data["tool_version"], str) or len(data["tool_version"]) > 128
    ):
        return False
    if (
        "pass_id" in data
        and data["pass_id"] is not None
        and (not isinstance(data["pass_id"], str) or len(data["pass_id"]) > 128)
    ):
        return False
    if (
        "backend" in data
        and data["backend"] is not None
        and (not isinstance(data["backend"], str) or len(data["backend"]) > 64)
    ):
        return False
    if (
        "phase" in data
        and data["phase"] is not None
        and (not isinstance(data["phase"], str) or len(data["phase"]) > 64)
    ):
        return False
    if (
        "solver_started" in data
        and data["solver_started"] is not None
        and not isinstance(data["solver_started"], bool)
    ):
        return False

    obs_list = data.get("observations")
    if not isinstance(obs_list, list) or len(obs_list) > 64:
        return False
    for obs in obs_list:
        if not isinstance(obs, dict) or not set(obs.keys()).issubset(_ALLOWED_OBS_KEYS):
            return False
        rule_id = obs.get("rule_id")
        rule_ver = obs.get("rule_version")
        sev = obs.get("severity")
        summary = obs.get("summary")
        if not isinstance(rule_id, str) or not _RULE_ID_RE.match(rule_id):
            return False
        if not isinstance(rule_ver, int) or isinstance(rule_ver, bool) or rule_ver < 1:
            return False
        if sev not in {"info", "warning", "error", "blocker"}:
            return False
        if not isinstance(summary, str) or not (1 <= len(summary) <= 512):
            return False
        if "facts" in obs:
            facts = obs["facts"]
            if not isinstance(facts, dict) or len(facts) > 32:
                return False
            for fv in facts.values():
                if fv is not None and not isinstance(fv, (str, int, float, bool)):
                    return False
        if "evidence" in obs:
            evs = obs["evidence"]
            if not isinstance(evs, list) or len(evs) > 16:
                return False
            for ev in evs:
                if not isinstance(ev, dict) or not set(ev.keys()).issubset(_ALLOWED_EV_KEYS):
                    return False
                if ev.get("type") not in {"log", "source", "layout_marker", "report", "metric"}:
                    return False

    arts = data.get("artifacts")
    if not isinstance(arts, list) or len(arts) > 64:
        return False
    for art in arts:
        if not isinstance(art, dict) or not set(art.keys()).issubset(_ALLOWED_ART_KEYS):
            return False
        role = art.get("role")
        rel_path = art.get("rel_path")
        sha = art.get("sha256")
        if not isinstance(role, str) or not (1 <= len(role) <= 64):
            return False
        if (
            not isinstance(rel_path, str)
            or not (1 <= len(rel_path) <= 512)
            or rel_path.startswith("/")
            or ".." in Path(rel_path).parts
        ):
            return False
        if sha is not None and (not isinstance(sha, str) or not _SHA256_RE.match(sha)):
            return False
    return True
