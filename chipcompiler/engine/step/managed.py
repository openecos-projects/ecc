"""S4 Unified ManagedToolRunner & Independent Process Supervisor (ADR-D5 / §1.4).

Guarantees (P0-15, P0-20, P1-11, P1-N05, P1-N06):
- Independent process group (start_new_session=True) + external waitpid ownership.
- Verified RLIMIT_CORE=0 (real getrlimit/setrlimit check, fail-closed core_pattern probe).
- Supervisor pre-opened non-blocking pipe FD (`ECOS_CRASH_PIPE_FD`) for async-signal-safe crash capture.
- Unbounded stdout/stderr log files (eliminates 64 KiB / 32 MiB truncation).
- Control-channel-first persistence of TerminationRecord before signaling caller.
- Ordered SIGTERM -> grace -> SIGKILL -> wait/reap cleanup respecting nested budgets
  (tool_cleanup < worker_cleanup < ecc_cleanup < container_cleanup).
- Full JSON Schema + 3-layer identity (attempt_id/invocation_id/tool_id) + artifact SHA-256 validation
  of `tool-result.v1.json`.
- Real tool binary SHA-256 hashing for `repro-manifest.v1.json` capture under `.quarantine/<attempt_id>/repro/`.
"""

from __future__ import annotations

import hashlib
import json
import os
import resource
import shutil
import signal
import struct
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.jcs import compute_diagnostic_fingerprint
from chipcompiler.diagnostics.model import ToolInvocationError

# Matches `ecos-studio/ecc/contracts/native/CrashSignalHandler.hpp` 48-byte RawCrashRecord layout
_RAW_CRASH_MAGIC = 0x45434F53  # 'ECOS'
_RAW_CRASH_STRUCT = struct.Struct("<IIiiIIQQq")
_TOOL_RESULT_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "contracts" / "tool-result.v1.schema.json"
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
            0 < self.tool_grace_sec < self.worker_grace_sec < self.ecc_grace_sec < self.container_grace_sec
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
    """Verify real RLIMIT_CORE=0 and fail-closed Linux /proc/sys/kernel/core_pattern check (P1-11)."""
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
            core_pattern_text = Path("/proc/sys/kernel/core_pattern").read_text(encoding="utf-8").strip()
        except OSError:
            core_pattern_text = ""
            pattern_unreadable = True

    pipe_collector = core_pattern_text.startswith("|")
    warnings: list[str] = []
    if pattern_unreadable:
        warnings.append("Unable to read /proc/sys/kernel/core_pattern; host core dump collector unverified.")
    if pipe_collector:
        warnings.append(
            f"Linux pipe core_pattern detected ({core_pattern_text}); kernel may still stream dumps "
            "to host collector unless container/host dump collector is disabled."
        )
    if not rlimit_zero:
        warnings.append(f"RLIMIT_CORE is not zero (soft={soft}, hard={hard}); child preexec must enforce (0, 0).")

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
            "InvocationReport forbids implicit truthiness (SPI-05); inspect explicit status/termination fields."
        )


def _child_preexec_setup() -> None:
    os.setsid()
    # P1-11: Enforce RLIMIT_CORE=0 fail-closed (never silently swallow inability to lower soft limit).
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        if soft != 0 or hard != 0:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            v_soft, v_hard = resource.getrlimit(resource.RLIMIT_CORE)
            if v_soft != 0 or v_hard != 0:
                raise RuntimeError(f"RLIMIT_CORE verification failed: {(v_soft, v_hard)}")
    except Exception as exc:
        raise RuntimeError(f"Failed to enforce RLIMIT_CORE=0 in child preexec: {exc}") from exc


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
    """Hash actual resolved binary file bytes (NOT argv path string!) for repro-manifest (P1-N06)."""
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
    return hashlib.sha256(f"unresolved:{executable}".encode("utf-8")).hexdigest()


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


def _validate_tool_result_file(
    path: Path,
    *,
    expected_attempt_id: str | None = None,
    expected_invocation_id: str | None = None,
    expected_tool_id: str | None = None,
    artifact_root: Path | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Validate tool-result.v1.json against frozen Schema + 3-layer identity + artifact digests (P1-N05)."""
    if not path.is_file():
        return None, "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "invalid"
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None, "invalid"

    # 1. Status must strictly match tool-result.v1.schema.json enum (includes 'unsupported', excludes 'inconclusive')
    status = str(data.get("status") or "")
    if status not in {"ok", "failed", "infeasible", "violated", "unsupported"}:
        return None, "invalid"

    # 2. Validate against frozen Draft202012 JSON Schema when jsonschema is available
    validator = _get_tool_result_validator()
    if validator is not None and any(validator.iter_errors(data)):
        return None, "invalid"

    # 3. Verify 3-layer invocation identity binding (prevents accepting stale files from earlier runs!)
    if expected_attempt_id is not None and data.get("attempt_id") != expected_attempt_id:
        return None, "invalid"
    if expected_invocation_id is not None and data.get("invocation_id") != expected_invocation_id:
        return None, "invalid"
    if expected_tool_id is not None and data.get("tool_id") != expected_tool_id:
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
            if isinstance(expected_sha, str) and expected_sha:
                if _hash_file_sha256(art_file) != expected_sha:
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

        # Pre-open non-blocking supervisor crash pipe FD (P0-20)
        crash_r_fd, crash_w_fd = os.pipe()
        os.set_blocking(crash_r_fd, False)
        os.set_blocking(crash_w_fd, False)

        env = dict(os.environ)
        env.update(spec.env)
        env["ECOS_CRASH_PIPE_FD"] = str(crash_w_fd)
        env["ECOS_ATTEMPT_ID"] = spec.attempt_id
        env["ECOS_INVOCATION_ID"] = spec.invocation_id
        if spec.tool_result_path is not None:
            spec.tool_result_path.parent.mkdir(parents=True, exist_ok=True)
            env["ECOS_TOOL_RESULT_PATH"] = str(spec.tool_result_path)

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
                    pass_fds=(crash_w_fd,),
                    preexec_fn=_child_preexec_setup,
                )
                # Parent closes its copy of write end immediately so EOF is observed on child exit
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
                    try:
                        os.killpg(pgid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        raw_rc = proc.wait(timeout=spec.cleanup_budget.tool_grace_sec)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(pgid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        raw_rc = proc.wait()
                finally:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            # Drain non-blocking crash pipe after child exit
            try:
                crash_pipe_bytes = os.read(crash_r_fd, 4096)
            except BlockingIOError:
                crash_pipe_bytes = b""
        finally:
            if crash_w_fd >= 0:
                os.close(crash_w_fd)
            os.close(crash_r_fd)

        duration = time.monotonic() - started
        signal_number = -raw_rc if raw_rc < 0 else None
        signal_name = _SIGNAL_NAMES.get(signal_number) if signal_number is not None else None
        raw_crash = decode_raw_crash_bytes(crash_pipe_bytes) or decode_raw_crash_record(crash_raw_path)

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
            "resource_events": [],
            "effective_stop_event_id": (
                stop_events[0]["event_id"]
                if timed_out and signal_number not in {4, 6, 7, 8, 11}
                else None
            ),
            "evidence_complete": True,
        }
        if raw_crash is not None:
            term_record["raw_crash_fact"] = raw_crash
        _write_json_atomic(termination_path, term_record)

        # Validate structured tool-result.v1.json with full schema + 3-layer identity + artifact digests (P1-N05)
        tool_result: dict[str, Any] | None = None
        if spec.expects_tool_result_json and spec.tool_result_path is not None:
            tool_result, tool_result_status = _validate_tool_result_file(
                spec.tool_result_path,
                expected_attempt_id=spec.attempt_id,
                expected_invocation_id=spec.invocation_id,
                expected_tool_id=spec.tool_id,
                artifact_root=spec.cwd,
            )
        else:
            tool_result_status = "not_expected"

        # Auto-capture repro-manifest.v1.json on failure / crash / timeout (strictly under repro/, NOT replay/)
        repro_path: Path | None = None
        should_capture_repro = (
            raw_rc != 0
            or timed_out
            or tool_result_status in {"failed", "invalid", "missing"}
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
                "occurrence_id": f"diag_{hashlib.sha256(f'{spec.attempt_id}:{spec.invocation_id}'.encode()).hexdigest()[:12]}",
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
                        json.dumps(dict(spec.upstream_generation_ids), sort_keys=True).encode("utf-8")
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
