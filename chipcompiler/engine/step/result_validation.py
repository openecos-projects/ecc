"""Managed tool invocation data structures, core-dump policy, crash decoder, and result validator.

Extracted from ``chipcompiler.engine.step.managed`` to keep modules cohesive and under 700 lines.
Re-exported by ``chipcompiler.engine.step.managed`` for backwards API compatibility.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import resource
import shutil
import stat
import struct
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Matches `ecos-studio/ecc/contracts/native/CrashSignalHandler.hpp` 48-byte RawCrashRecord layout
_RAW_CRASH_MAGIC = 0x45434F53  # 'ECOS'
_RAW_CRASH_STRUCT = struct.Struct("<IIiiIIQQq")
_TOOL_RESULT_SCHEMA_PATH = (
    Path(__file__).resolve().parents[3] / "contracts" / "tool-result.v1.schema.json"
)
_CACHED_TOOL_RESULT_VALIDATOR: Any = None

_SIGNAL_NAMES: dict[int, str] = {
    4: "SIGILL",
    6: "SIGABRT",
    7: "SIGBUS",
    8: "SIGFPE",
    9: "SIGKILL",
    11: "SIGSEGV",
    15: "SIGTERM",
}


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
class CoreDumpPolicyStatus:
    rlimit_core_zero: bool
    core_pattern: str
    pipe_collector_detected: bool
    safe: bool
    warning: str | None = None


def inspect_core_dump_policy(
    *,
    core_pattern_text: str | None = None,
    rlimit_core: tuple[int, int] | None = None,
) -> CoreDumpPolicyStatus:
    """Verify real RLIMIT_CORE=0 and fail-closed Linux core_pattern check (P1-11)."""
    if rlimit_core is None:
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        except (ValueError, OSError):
            soft, hard = (-1, -1)
    else:
        soft, hard = rlimit_core
    rlimit_zero = soft == 0 and hard == 0

    pattern_unreadable = False
    if core_pattern_text is None:
        try:
            core_pattern_text = (
                Path("/proc/sys/kernel/core_pattern").read_text(encoding="utf-8").strip()
            )
        except OSError:
            core_pattern_text = ""
            pattern_unreadable = True

    pipe_collector = core_pattern_text.startswith("|")
    warnings: list[str] = []
    if pattern_unreadable:
        warnings.append(
            "Unable to read /proc/sys/kernel/core_pattern; host core dump collector unverified."
        )
    if pipe_collector:
        warnings.append(
            f"Linux pipe core_pattern detected ({core_pattern_text}); "
            "kernel may still stream dumps "
            "to host collector unless container/host dump collector is disabled."
        )
    if not rlimit_zero:
        warnings.append(
            f"RLIMIT_CORE is not zero (soft={soft}, hard={hard}); "
            "child preexec must enforce (0, 0)."
        )

    safe = (not pattern_unreadable) and (not pipe_collector)
    return CoreDumpPolicyStatus(
        rlimit_core_zero=rlimit_zero,
        core_pattern=core_pattern_text,
        pipe_collector_detected=pipe_collector,
        safe=safe,
        warning=" ".join(warnings) if warnings else None,
    )


def decode_raw_crash_bytes(raw: bytes) -> dict[str, Any] | None:
    """Out-of-process decoder for CrashSignalHandler.hpp binary RawCrashRecord bytes."""
    if len(raw) < _RAW_CRASH_STRUCT.size:
        return None
    (
        magic,
        version,
        sig_num,
        sig_code,
        stage_id,
        _reserved,
        fault_addr,
        pc,
        pid,
    ) = _RAW_CRASH_STRUCT.unpack_from(raw, 0)
    if magic != _RAW_CRASH_MAGIC or version != 1:
        return None
    return {
        "schema_version": 1,
        "signal_number": sig_num,
        "signal_name": _SIGNAL_NAMES.get(sig_num, f"SIG{sig_num}"),
        "si_code": sig_code,
        "stage_id": stage_id,
        "pid": pid,
        "fault_addr_hex": hex(fault_addr),
        "pc_hex": hex(pc),
    }


def decode_raw_crash_record(path: Path) -> dict[str, Any] | None:
    """Out-of-process decoder for CrashSignalHandler.hpp binary RawCrashRecord file."""
    if not path.is_file():
        return None
    return decode_raw_crash_bytes(path.read_bytes())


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


_PR_GET_DUMPABLE = 3
_PR_SET_DUMPABLE = 4


def _enforce_pr_set_dumpable_zero() -> bool:
    """Enforce Linux PR_SET_DUMPABLE=0 so host pipe core collectors cannot dump core (P1-11)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None)
        if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            return False
        return libc.prctl(_PR_GET_DUMPABLE, 0, 0, 0, 0) == 0
    except Exception:
        return False


def _child_preexec_setup() -> None:
    os.setsid()
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        if soft != 0 or hard != 0:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            v_soft, v_hard = resource.getrlimit(resource.RLIMIT_CORE)
            if v_soft != 0 or v_hard != 0:
                raise RuntimeError(f"RLIMIT_CORE verification failed: {(v_soft, v_hard)}")
        if sys.platform.startswith("linux") and not _enforce_pr_set_dumpable_zero():
            raise RuntimeError("PR_SET_DUMPABLE=0 verification failed")
    except Exception as exc:
        raise RuntimeError(
            f"Failed to enforce RLIMIT_CORE=0 / PR_SET_DUMPABLE=0 in child preexec: {exc}"
        ) from exc


def _redact_argv(argv: Sequence[str], cwd: Path) -> list[str]:
    redacted: list[str] = []
    cwd_str = str(cwd)
    for token in argv:
        if token.startswith(cwd_str):
            redacted.append("<cwd>" + token[len(cwd_str) :])
        else:
            redacted.append(token)
    return redacted


def _hash_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_tool_binary_sha256(executable: str, cwd: Path | None = None) -> str:
    """Hash actual resolved binary file bytes (not argv path string) for repro-manifest."""
    candidate = Path(executable)
    if not candidate.is_absolute():
        if cwd is not None and (cwd / candidate).is_file():
            candidate = cwd / candidate
        else:
            found = shutil.which(executable)
            if found:
                candidate = Path(found)
    if candidate.is_file():
        return _hash_file_sha256(candidate.resolve())
    return hashlib.sha256(f"unresolved:{executable}".encode()).hexdigest()


def _get_tool_result_validator() -> Any:
    global _CACHED_TOOL_RESULT_VALIDATOR
    if _CACHED_TOOL_RESULT_VALIDATOR is None and _TOOL_RESULT_SCHEMA_PATH.is_file():
        try:
            from jsonschema import Draft202012Validator

            schema = json.loads(_TOOL_RESULT_SCHEMA_PATH.read_text(encoding="utf-8"))
            _CACHED_TOOL_RESULT_VALIDATOR = Draft202012Validator(schema)
        except ImportError:
            _CACHED_TOOL_RESULT_VALIDATOR = False
    return _CACHED_TOOL_RESULT_VALIDATOR if _CACHED_TOOL_RESULT_VALIDATOR else None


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


def _validate_tool_result_file(
    path: Path,
    *,
    expected_attempt_id: str | None = None,
    expected_invocation_id: str | None = None,
    expected_tool_id: str | None = None,
    expected_pass_id: str | None = None,
    artifact_root: Path | None = None,
    result_dir_fd: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Validate tool-result.v1.json via trusted ``dir_fd`` + ``O_NOFOLLOW`` against Schema,
    identity, pass binding, and digests (P1-N05 / R11-02).
    """
    from chipcompiler.data.step.generation_lock import open_dir_nofollow, verify_dir_fd_identity
    from chipcompiler.diagnostics.core.model import WorkspaceError

    own_dir_fd = False
    active_dir_fd = result_dir_fd
    try:
        if active_dir_fd is not None and active_dir_fd >= 0:
            try:
                verify_dir_fd_identity(active_dir_fd, path.parent)
            except (OSError, WorkspaceError):
                return None, "invalid"
        else:
            try:
                active_dir_fd = open_dir_nofollow(path.parent, (), create=False)
                own_dir_fd = True
            except FileNotFoundError:
                return None, "missing"
            except (OSError, WorkspaceError):
                return None, "invalid"

        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            rfd = os.open(path.name, open_flags, dir_fd=active_dir_fd)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "invalid"
        try:
            st = os.fstat(rfd)
            if not stat.S_ISREG(st.st_mode):
                return None, "invalid"
            chunks: list[bytes] = []
            while chunk := os.read(rfd, 1024 * 1024):
                chunks.append(chunk)
            raw_text = b"".join(chunks).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None, "invalid"
        finally:
            os.close(rfd)
    finally:
        if own_dir_fd and active_dir_fd is not None and active_dir_fd >= 0:
            os.close(active_dir_fd)

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, "invalid"
    if not isinstance(data, dict) or not _validate_tool_result_structure(data):
        return None, "invalid"

    status = str(data.get("status") or "")
    validator = _get_tool_result_validator()
    if validator is not None and any(validator.iter_errors(data)):
        return None, "invalid"

    if expected_attempt_id is not None and data.get("attempt_id") != expected_attempt_id:
        return None, "invalid"
    if expected_invocation_id is not None and data.get("invocation_id") != expected_invocation_id:
        return None, "invalid"
    if expected_tool_id is not None and data.get("tool_id") != expected_tool_id:
        return None, "invalid"
    if expected_pass_id is not None and data.get("pass_id") != expected_pass_id:
        return None, "invalid"

    artifacts = data.get("artifacts")
    if isinstance(artifacts, list) and artifact_root is not None:
        resolved_root = artifact_root.resolve()
        for art in artifacts:
            if not isinstance(art, dict):
                return None, "invalid"
            rel_path = str(art.get("rel_path") or "")
            if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
                return None, "invalid"
            art_file = (resolved_root / rel_path).resolve()
            try:
                art_file.relative_to(resolved_root)
            except ValueError:
                return None, "invalid"
            if not art_file.is_file():
                return None, "invalid"
            expected_sha = art.get("sha256")
            if (
                isinstance(expected_sha, str)
                and expected_sha
                and _hash_file_sha256(art_file) != expected_sha
            ):
                return None, "invalid"

    return data, "ok" if status == "ok" else "failed"


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
