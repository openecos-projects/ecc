"""S4 Unified ManagedToolRunner & Independent Process Supervisor (ADR-D5 / §1.4).

Guarantees (P0-15, P0-20, P1-11, P1-N05, P1-N06):
- Independent process group (start_new_session=True) + external waitpid ownership.
- Verified RLIMIT_CORE=0 (real getrlimit/setrlimit check, fail-closed core_pattern probe).
- Supervisor pre-opened non-blocking pipe FD (`ECOS_CRASH_PIPE_FD`) for async-signal-safe crash
  capture.
- Unbounded stdout/stderr log files (eliminates 64 KiB / 32 MiB truncation).
- Control-channel-first persistence of TerminationRecord before signaling caller.
- Ordered SIGTERM -> grace -> SIGKILL -> wait/reap cleanup respecting nested budgets
  (tool_cleanup < worker_cleanup < ecc_cleanup < container_cleanup).
- Full JSON Schema + 3-layer identity (attempt_id/invocation_id/tool_id) + artifact SHA-256
  validation
  of `tool-result.v1.json`.
- Real tool binary SHA-256 hashing for `repro-manifest.v1.json` capture under
  `.quarantine/<attempt_id>/repro/`.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.jcs import compute_diagnostic_fingerprint
from chipcompiler.diagnostics.model import ToolInvocationError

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
    # P1-11: Enforce BOTH RLIMIT_CORE=0 AND Linux PR_SET_DUMPABLE=0 fail-closed!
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
    """Zero-dependency pure-Python structural validator mirroring tool-result.v1.schema.json
    (P1-N05).

    Ensures strict Schema enforcement even in environments without `jsonschema` installed!
    """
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
    import stat

    from chipcompiler.data.step.generation_lock import open_dir_nofollow, verify_dir_fd_identity
    from chipcompiler.diagnostics.model import WorkspaceError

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

    # 1. Status must strictly match tool-result.v1.schema.json enum (includes 'unsupported',
    # excludes 'inconclusive')
    status = str(data.get("status") or "")

    # 2. Validate against frozen Draft202012 JSON Schema when jsonschema is also available
    validator = _get_tool_result_validator()
    if validator is not None and any(validator.iter_errors(data)):
        return None, "invalid"

    # 3. Verify 3-layer invocation identity + pass_id binding (prevents accepting stale files from
    # earlier runs!)
    if expected_attempt_id is not None and data.get("attempt_id") != expected_attempt_id:
        return None, "invalid"
    if expected_invocation_id is not None and data.get("invocation_id") != expected_invocation_id:
        return None, "invalid"
    if expected_tool_id is not None and data.get("tool_id") != expected_tool_id:
        return None, "invalid"
    if expected_pass_id is not None and data.get("pass_id") != expected_pass_id:
        return None, "invalid"

    # 4. Verify declared artifacts exist inside artifact_root and match SHA-256 when provided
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


class ProcessManagedToolRunner:
    """Authoritative ManagedToolRunner implementation (S4)."""

    def invoke(self, spec: InvocationSpec) -> InvocationReport:
        spec.cleanup_budget.validate()
        if not spec.argv:
            raise ToolInvocationError("tool.invalid_argv", "InvocationSpec.argv cannot be empty")

        log_dir = spec.log_dir or (spec.cwd / "logs" / spec.invocation_id)
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout_log = log_dir / "stdout.log"
        stderr_log = log_dir / "stderr.log"
        crash_raw_path = log_dir / "crash.raw"
        termination_path = log_dir / f"term_{spec.attempt_id}_{spec.invocation_id}.json"

        # P1-11: Inspect host core dump collector policy before launching child.
        # Note: Linux preserves RLIMIT_CORE=0 across execve(), but resets PR_SET_DUMPABLE to 1
        # on execve(); first-party native binaries enforce post-exec PR_SET_DUMPABLE=0 inside
        # CrashSignalGuard::DisableCoreDumps(), while strict mode fails closed on pipe collectors.
        core_policy = inspect_core_dump_policy()
        strict_core = (
            spec.strict_core_policy
            or os.environ.get("ECOS_STRICT_CORE_POLICY") == "1"
            or os.environ.get("ECOS_PRODUCTION") == "1"
        )
        if strict_core and not core_policy.safe:
            raise ToolInvocationError(
                "runtime.unsafe_core_dump_policy",
                core_policy.warning
                or "Host core dump collector policy is unsafe for managed tool execution",
            )

        # Pre-open non-blocking supervisor crash pipe FD (P0-20)
        crash_r_fd, crash_w_fd = os.pipe()
        os.set_blocking(crash_r_fd, False)
        os.set_blocking(crash_w_fd, False)

        # P0-21: Pre-open trusted staging directory FD for fixed `tool-result.v1.json` (fail-closed;
        # no env filename override!).
        result_dir_fd = -1
        env = dict(os.environ) if spec.inherit_env else {}
        env.update(spec.env)
        env["ECOS_CRASH_PIPE_FD"] = str(crash_w_fd)
        env["ECOS_ATTEMPT_ID"] = spec.attempt_id
        env["ECOS_INVOCATION_ID"] = spec.invocation_id
        if spec.pass_id is not None:
            env["ECOS_PASS_ID"] = spec.pass_id
        pass_fds: list[int] = [crash_w_fd]
        if spec.tool_result_path is not None:
            from chipcompiler.data.step.generation_lock import open_dir_nofollow
            from chipcompiler.diagnostics.model import WorkspaceError

            if spec.tool_result_path.name != "tool-result.v1.json":
                os.close(crash_r_fd)
                os.close(crash_w_fd)
                raise ToolInvocationError(
                    "tool.invalid_result_filename",
                    f"tool_result_path filename must be fixed 'tool-result.v1.json', "
                    f"got {spec.tool_result_path.name!r}",
                )
            env.pop("ECOS_TOOL_RESULT_FILENAME", None)
            result_parent = spec.tool_result_path.parent
            try:
                parts = result_parent.parts
                if ".staging" in parts:
                    stg_idx = parts.index(".staging")
                    anchor = Path(*parts[:stg_idx]) if stg_idx > 0 else Path(".")
                    rel_parts = parts[stg_idx:]
                    result_dir_fd = open_dir_nofollow(anchor, rel_parts, create=True)
                elif result_parent.is_relative_to(spec.cwd):
                    rel_parts = result_parent.relative_to(spec.cwd).parts
                    result_dir_fd = open_dir_nofollow(spec.cwd, rel_parts, create=True)
                else:
                    result_dir_fd = open_dir_nofollow(
                        result_parent.parent, (result_parent.name,), create=True
                    )
            except (OSError, WorkspaceError) as exc:
                os.close(crash_r_fd)
                os.close(crash_w_fd)
                raise ToolInvocationError(
                    "tool.result_dir_untrusted",
                    f"Failed to open trusted dirfd for {result_parent}: {exc}",
                ) from exc
            env["ECOS_TOOL_RESULT_DIR_FD"] = str(result_dir_fd)
            env["ECOS_TOOL_RESULT_PATH"] = str(spec.tool_result_path)
            pass_fds.append(result_dir_fd)

        # P1-N08: Snapshot real cgroup memory.events before spawn so resource_events is
        # evidence-backed (not hardcoded []).
        def _read_self_cgroup_oom_kills() -> tuple[str | None, int | None]:
            try:
                cg_raw = Path("/proc/self/cgroup").read_text(encoding="utf-8")
                cg_rel = None
                for line in cg_raw.splitlines():
                    parts = line.split(":", 2)
                    if len(parts) == 3 and parts[0] == "0":
                        cg_rel = parts[2].strip("/")
                        break
                if cg_rel is None:
                    return None, None
                ev_path = Path("/sys/fs/cgroup") / cg_rel / "memory.events"
                if not ev_path.is_file():
                    return cg_rel, None
                for line in ev_path.read_text(encoding="utf-8").splitlines():
                    k, _, v = line.partition(" ")
                    if k == "oom_kill" and v.strip().isdigit():
                        return cg_rel, int(v.strip())
                return cg_rel, None
            except OSError:
                return None, None

        # R12-02: Single outer descriptor cleanup boundary covering spawn, wait, termination-record
        # persistence, and result validation so NO OSError/exception can ever leak result_dir_fd!
        try:
            cg_before_path, oom_before = _read_self_cgroup_oom_kills()

            started = time.monotonic()
            timed_out = False
            stop_events: list[dict[str, Any]] = []
            crash_pipe_bytes = b""

            try:
                with stdout_log.open("wb") as out_fh, stderr_log.open("wb") as err_fh:
                    proc = subprocess.Popen(
                        list(spec.argv),
                        cwd=str(spec.cwd),
                        env=env,
                        stdout=out_fh,
                        stderr=err_fh,
                        pass_fds=tuple(pass_fds),
                        preexec_fn=_child_preexec_setup,
                    )
                    # Parent closes its copy of write end immediately after spawn, while retaining
                    # result_dir_fd so post-exit tool-result validation reads ONLY the original
                    # trusted directory inode and rejects post-spawn parent replacement (R11-02).
                    os.close(crash_w_fd)
                    crash_w_fd = -1
                    pgid = proc.pid
                    try:
                        raw_rc = proc.wait(timeout=spec.timeout_sec)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        stop_events.append(
                            {
                                "event_id": f"stop_timeout_{spec.invocation_id}",
                                "reason": "step_timeout",
                                "accepted_seq": 1,
                                "dispatch_state": "sent",
                            }
                        )
                        with suppress(ProcessLookupError):
                            os.killpg(pgid, signal.SIGTERM)
                        try:
                            raw_rc = proc.wait(timeout=spec.cleanup_budget.tool_grace_sec)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                os.killpg(pgid, signal.SIGKILL)
                            raw_rc = proc.wait()
                    finally:
                        with suppress(ProcessLookupError):
                            os.killpg(pgid, signal.SIGKILL)
                # Drain non-blocking crash pipe after child exit
                try:
                    crash_pipe_bytes = os.read(crash_r_fd, 4096)
                except BlockingIOError:
                    crash_pipe_bytes = b""
            finally:
                if crash_w_fd >= 0:
                    os.close(crash_w_fd)
                    crash_w_fd = -1
                if crash_r_fd >= 0:
                    os.close(crash_r_fd)
                    crash_r_fd = -1

            duration = time.monotonic() - started
            signal_number = -raw_rc if raw_rc < 0 else None
            signal_name = _SIGNAL_NAMES.get(signal_number) if signal_number is not None else None
            raw_crash = decode_raw_crash_bytes(crash_pipe_bytes) or decode_raw_crash_record(
                crash_raw_path
            )

            cg_after_path, oom_after = _read_self_cgroup_oom_kills()
            resource_events: list[dict[str, Any]] = []
            if (
                cg_before_path is not None
                and cg_after_path == cg_before_path
                and oom_before is not None
                and oom_after is not None
                and oom_after >= oom_before
            ):
                delta = oom_after - oom_before
                if delta > 0:
                    resource_events.append(
                        {
                            "kind": "oom_kill",
                            "oom_killed": True,
                            "oom_kill_delta": delta,
                            "control_group": cg_after_path,
                        }
                    )

            # Control-channel-first persistence of TerminationRecord
            term_record: dict[str, Any] = {
                "schema_version": 1,
                "termination_id": f"term_{spec.attempt_id}_{spec.invocation_id}",
                "attempt_id": spec.attempt_id,
                "scope": "invocation",
                "runtime_identity": {
                    "pid": proc.pid,
                    "pgid": pgid,
                    "tool_id": spec.tool_id,
                    "tool_version": spec.tool_version,
                    "pass_id": spec.pass_id,
                    "invocation_id": spec.invocation_id,
                },
                "observed_exit": {
                    "kind": "posix_child",
                    "raw_returncode": raw_rc,
                    "signal_number": signal_number,
                    "signal_name": signal_name,
                    "source": "waitpid",
                },
                "stop_events": stop_events,
                "resource_events": resource_events,
                "effective_stop_event_id": (
                    stop_events[0]["event_id"]
                    if timed_out and signal_number not in {4, 6, 7, 8, 11}
                    else None
                ),
                "evidence_complete": True,
                "core_dump_policy": {
                    "safe": core_policy.safe,
                    "pipe_collector_detected": core_policy.pipe_collector_detected,
                    "rlimit_core_zero": core_policy.rlimit_core_zero,
                    "preexec_rlimit_core_zero": True,
                    # Linux resets PR_SET_DUMPABLE on execve(); never claim true from preexec alone!
                    "child_pr_set_dumpable_zero": False,
                    "warning": core_policy.warning,
                },
            }
            if raw_crash is not None:
                term_record["raw_crash_fact"] = raw_crash
            _write_json_atomic(termination_path, term_record)

            # Validate structured tool-result.v1.json with full schema + 3-layer identity + pass
            # binding + artifact digests via the pre-opened trusted result_dir_fd (P1-N05 / R11-02).
            tool_result: dict[str, Any] | None = None
            if spec.expects_tool_result_json and spec.tool_result_path is not None:
                tool_result, tool_result_status = _validate_tool_result_file(
                    spec.tool_result_path,
                    expected_attempt_id=spec.attempt_id,
                    expected_invocation_id=spec.invocation_id,
                    expected_tool_id=spec.tool_id,
                    expected_pass_id=spec.pass_id,
                    artifact_root=spec.cwd,
                    result_dir_fd=result_dir_fd if result_dir_fd >= 0 else None,
                )
            else:
                tool_result_status = "not_expected"
        finally:
            if crash_w_fd >= 0:
                os.close(crash_w_fd)
                crash_w_fd = -1
            if crash_r_fd >= 0:
                os.close(crash_r_fd)
                crash_r_fd = -1
            if result_dir_fd >= 0:
                os.close(result_dir_fd)
                result_dir_fd = -1

        # Auto-capture repro-manifest.v1.json on failure / crash / timeout (strictly under repro/,
        # NOT replay/)
        repro_path: Path | None = None
        should_capture_repro = (
            raw_rc != 0 or timed_out or tool_result_status in {"failed", "invalid", "missing"}
        )
        if should_capture_repro and spec.quarantine_dir is not None:
            repro_dir = spec.quarantine_dir / "repro"
            repro_dir.mkdir(parents=True, exist_ok=True)
            repro_path = repro_dir / "repro-manifest.v1.json"
            fp = compute_diagnostic_fingerprint(
                code=f"tool.{signal_name.lower()}" if signal_name else "tool.unclassified_failure",
                scope="invocation",
                canonical_step_token=spec.step_id,
                tool_name=spec.tool_id,
                substage=spec.pass_id,
                termination_signal_or_type=signal_name or str(raw_rc),
            )
            env_whitelist = {
                k: v
                for k, v in spec.env.items()
                if k in {"OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "CUDA_VISIBLE_DEVICES"}
            }
            manifest_payload = {
                "schema_version": 1,
                "attempt_id": spec.attempt_id,
                "invocation_id": spec.invocation_id,
                "occurrence_id": (
                    "diag_"
                    + hashlib.sha256(
                        f"{spec.attempt_id}:{spec.invocation_id}".encode()
                    ).hexdigest()[:12]
                ),
                "fingerprint": fp,
                "runtime_identity": {
                    "step_id": spec.step_id,
                    "step_kind": spec.step_kind,
                    "capability": spec.capability,
                    "tool_id": spec.tool_id,
                    "tool_version": spec.tool_version,
                    "tool_artifact_sha256": compute_tool_binary_sha256(spec.argv[0], cwd=spec.cwd),
                    "backend": spec.backend,
                    "pass_id": spec.pass_id,
                    "seed": spec.seed,
                    "threads": spec.threads,
                },
                "inputs": {
                    "upstream_generation_ids": dict(spec.upstream_generation_ids),
                    "input_manifest_sha256": hashlib.sha256(
                        json.dumps(dict(spec.upstream_generation_ids), sort_keys=True).encode(
                            "utf-8"
                        )
                    ).hexdigest(),
                    "effective_config_ref": "repro/effective_config.json",
                    "env_whitelist": env_whitelist,
                },
                "invocation_template": {
                    "argv_redacted": _redact_argv(spec.argv, spec.cwd),
                    "cwd_role": "staging_pass_dir",
                },
                "diagnostics_ref": f"diagnostics/{spec.attempt_id}.json",
                "termination_ref": str(termination_path.name),
            }
            _write_json_atomic(repro_path, manifest_payload)

        return InvocationReport(
            invocation_id=spec.invocation_id,
            attempt_id=spec.attempt_id,
            step_id=spec.step_id,
            tool_id=spec.tool_id,
            tool_version=spec.tool_version,
            raw_returncode=raw_rc,
            signal_number=signal_number,
            signal_name=signal_name,
            timed_out=timed_out,
            duration_sec=duration,
            stdout_log_path=stdout_log,
            stderr_log_path=stderr_log,
            termination_record_path=termination_path,
            termination_record=term_record,
            tool_result=tool_result,
            tool_result_status=tool_result_status,
            raw_crash_fact=raw_crash,
            repro_manifest_path=repro_path,
        )
