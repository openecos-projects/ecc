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

import hashlib
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from chipcompiler.diagnostics.core.jcs import compute_diagnostic_fingerprint
from chipcompiler.diagnostics.core.model import ToolInvocationError
from chipcompiler.runtime.protocol.invocation import (
    CleanupBudget,
    InvocationReport,
    InvocationSpec,
    _validate_tool_result_structure,
)
from chipcompiler.runtime.protocol.termination import (
    normalize_termination_exit,
    record_child_termination,
)
from chipcompiler.runtime.supervisor.validation import (
    _RAW_CRASH_MAGIC,
    _RAW_CRASH_STRUCT,
    _SIGNAL_NAMES,
    CoreDumpPolicyStatus,
    _child_preexec_setup,
    _enforce_pr_set_dumpable_zero,
    _get_tool_result_validator,
    _hash_file_sha256,
    _redact_argv,
    _validate_tool_result_file,
    _write_json_atomic,
    compute_tool_binary_sha256,
    decode_raw_crash_bytes,
    decode_raw_crash_record,
    inspect_core_dump_policy,
)
from chipcompiler.runtime.worker.signals import arm_parent_death_signal

__all__ = [
    "_RAW_CRASH_MAGIC",
    "_RAW_CRASH_STRUCT",
    "_SIGNAL_NAMES",
    "CleanupBudget",
    "CoreDumpPolicyStatus",
    "InvocationReport",
    "InvocationSpec",
    "ProcessManagedToolRunner",
    "_child_preexec_setup",
    "_enforce_pr_set_dumpable_zero",
    "_get_tool_result_validator",
    "_hash_file_sha256",
    "_redact_argv",
    "_validate_tool_result_file",
    "_validate_tool_result_structure",
    "_write_json_atomic",
    "compute_tool_binary_sha256",
    "decode_raw_crash_bytes",
    "decode_raw_crash_record",
    "inspect_core_dump_policy",
    "record_invocation",
]


def record_invocation(spec: InvocationSpec, report: InvocationReport) -> int:
    """Publish the child wait status and stop evidence before reading tool output."""
    term = report.termination_record
    rc, signal_number = normalize_termination_exit(
        term, raw_returncode=report.raw_returncode, signal_number=report.signal_number
    )
    if rc is None:
        rc = 1
    record_child_termination(
        {
            "attempt_id": spec.attempt_id,
            "invocation_id": spec.invocation_id,
            "tool_id": spec.tool_id,
            "raw_returncode": rc,
            "signal_number": signal_number,
            "timed_out": report.timed_out,
            "stop_events": list(term.get("stop_events") or []),
            "effective_stop_event_id": term.get("effective_stop_event_id"),
            "tool_result_status": report.tool_result_status,
        }
    )
    return rc


def _exchange_lines(
    proc: subprocess.Popen[bytes],
    log: BinaryIO,
    reply: Callable[[str], str | None],
    timeout: float | None,
) -> int:
    """Drain interactive output and answer complete lines within the invocation deadline."""
    assert proc.stdin and proc.stdout
    started = time.monotonic()

    def remaining() -> float | None:
        if timeout is None:
            return None
        left = timeout - (time.monotonic() - started)
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return left

    with proc.stdin, proc.stdout, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        pending = b""
        while True:
            if not selector.select(remaining()):
                continue
            # A partial line must never block the timeout or hide a second prompt.
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                if pending:
                    reply(pending.decode(errors="replace"))
                break
            log.write(chunk)
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            for line in lines:
                response = reply(line.decode(errors="replace"))
                if response is not None:
                    proc.stdin.write(response.encode())
                    proc.stdin.flush()
    return proc.wait(timeout=remaining())


class _Cancelled(BaseException):
    """Unwind the active wait before forwarding the supervisor's SIGTERM."""


def _cancel(_signum, _frame) -> None:
    raise _Cancelled


@dataclass(eq=False, kw_only=True)
class ProcessManagedToolRunner:
    """Authoritative ManagedToolRunner implementation (S4)."""

    # Local I/O choices stay out of the serializable invocation contract.
    merge_stderr: bool = False
    stdout_fd: int | None = None
    mirror_log_path: Path | None = None
    stdin_devnull: bool = False
    reply: Callable[[str], str | None] | None = None

    def _wait(
        self, proc: subprocess.Popen[bytes], spec: InvocationSpec, log: BinaryIO
    ) -> tuple[int, bool]:
        # setsid isolates the tool from the worker's process group. Forward a
        # default SIGTERM to the whole tool group and preserve the worker's
        # signal exit after cleanup. Leave application signal handlers alone.
        forward = (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        )
        cancelled = False
        try:
            if forward:
                signal.signal(signal.SIGTERM, _cancel)
            if self.reply is None:
                return proc.wait(timeout=spec.timeout_sec), False
            return _exchange_lines(proc, log, self.reply, spec.timeout_sec), False
        except (subprocess.TimeoutExpired, _Cancelled) as stopped:
            cancelled = isinstance(stopped, _Cancelled)
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                return proc.wait(timeout=spec.cleanup_budget.tool_grace_sec), True
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                return proc.wait(), True
        finally:
            if forward:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                proc.wait()
            if cancelled:
                signal.raise_signal(signal.SIGTERM)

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

        # R12-02 / R13-11: Single outer descriptor cleanup boundary spanning os.pipe(), pipe
        # configuration, trusted result dirfd opening, spawn, wait, termination-record persistence,
        # and result validation so NO OSError/exception anywhere can ever leak FDs!
        crash_r_fd = -1
        crash_w_fd = -1
        result_dir_fd = -1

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

        try:
            # Pre-open non-blocking supervisor crash pipe FD (P0-20 / R13-11)
            crash_r_fd, crash_w_fd = os.pipe()
            os.set_blocking(crash_r_fd, False)
            os.set_blocking(crash_w_fd, False)

            # P0-21: Pre-open trusted staging directory FD for fixed `tool-result.v1.json`
            env = dict(os.environ) if spec.inherit_env else {}
            env.update(spec.env)
            env["ECOS_CRASH_PIPE_FD"] = str(crash_w_fd)
            env["ECOS_ATTEMPT_ID"] = spec.attempt_id
            env["ECOS_INVOCATION_ID"] = spec.invocation_id
            if spec.pass_id is not None:
                env["ECOS_PASS_ID"] = spec.pass_id
            pass_fds: list[int] = [crash_w_fd]
            if spec.tool_result_path is not None:
                from chipcompiler.diagnostics.core.model import WorkspaceError
                from chipcompiler.utility.directory import open_dir_nofollow

                if spec.tool_result_path.name != "tool-result.v1.json":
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
                        result_dir_fd = open_dir_nofollow(
                            anchor, rel_parts, create=True, error_cls=WorkspaceError
                        )
                    elif result_parent.is_relative_to(spec.cwd):
                        rel_parts = result_parent.relative_to(spec.cwd).parts
                        result_dir_fd = open_dir_nofollow(
                            spec.cwd, rel_parts, create=True, error_cls=WorkspaceError
                        )
                    else:
                        result_dir_fd = open_dir_nofollow(
                            result_parent.parent,
                            (result_parent.name,),
                            create=True,
                            error_cls=WorkspaceError,
                        )
                except (OSError, WorkspaceError) as exc:
                    raise ToolInvocationError(
                        "tool.result_dir_untrusted",
                        f"Failed to open trusted dirfd for {result_parent}: {exc}",
                    ) from exc
                env["ECOS_TOOL_RESULT_DIR_FD"] = str(result_dir_fd)
                env["ECOS_TOOL_RESULT_PATH"] = str(spec.tool_result_path)
                pass_fds.append(result_dir_fd)

            cg_before_path, oom_before = _read_self_cgroup_oom_kills()

            started = time.monotonic()
            stop_events: list[dict[str, Any]] = []
            crash_pipe_bytes = b""
            supervisor_pid = os.getpid()

            def prepare_child() -> None:
                if sys.platform == "linux":
                    arm_parent_death_signal(supervisor_pid)
                _child_preexec_setup()

            try:
                use_mirror = (
                    self.mirror_log_path is not None
                    and self.reply is None
                    and self.stdout_fd is None
                )
                with stdout_log.open("wb") as out_fh, stderr_log.open("wb") as err_fh:
                    mirror_fh: BinaryIO | None = None
                    pump_thread: threading.Thread | None = None
                    if use_mirror:
                        assert self.mirror_log_path is not None
                        self.mirror_log_path.parent.mkdir(parents=True, exist_ok=True)
                        if self.mirror_log_path.is_symlink():
                            raise ToolInvocationError(
                                "tool.unsafe_mirror_log",
                                "Refusing to mirror tool output to symlink: "
                                f"{self.mirror_log_path}",
                            )
                        mirror_fh = self.mirror_log_path.open("wb")
                    try:
                        stdin = subprocess.DEVNULL if self.stdin_devnull else None
                        stdout = (
                            subprocess.PIPE
                            if (self.reply is not None or use_mirror)
                            else (self.stdout_fd if self.stdout_fd is not None else out_fh)
                        )
                        proc = subprocess.Popen(
                            list(spec.argv),
                            cwd=str(spec.cwd),
                            env=env,
                            stdin=subprocess.PIPE if self.reply is not None else stdin,
                            stdout=stdout,
                            stderr=subprocess.STDOUT if self.merge_stderr else err_fh,
                            pass_fds=tuple(pass_fds),
                            preexec_fn=prepare_child,
                        )
                        # Parent closes its copy of write end immediately after spawn, while
                        # retaining result_dir_fd so post-exit tool-result validation reads ONLY
                        # the original trusted directory inode (R11-02).
                        os.close(crash_w_fd)
                        crash_w_fd = -1
                        pgid = proc.pid
                        if use_mirror and proc.stdout is not None and mirror_fh is not None:
                            pipe_fd = proc.stdout.fileno()

                            def _pump_mirror() -> None:
                                try:
                                    while True:
                                        chunk = os.read(pipe_fd, 8192)
                                        if not chunk:
                                            break
                                        out_fh.write(chunk)
                                        out_fh.flush()
                                        mirror_fh.write(chunk)
                                        mirror_fh.flush()
                                except OSError:
                                    pass
                                finally:
                                    with suppress(OSError):
                                        if proc.stdout is not None:
                                            proc.stdout.close()

                            pump_thread = threading.Thread(target=_pump_mirror, daemon=True)
                            pump_thread.start()
                        raw_rc, timed_out = self._wait(proc, spec, out_fh)
                        if timed_out:
                            stop_events.append(
                                {
                                    "event_id": f"stop_timeout_{spec.invocation_id}",
                                    "reason": "step_timeout",
                                    "accepted_seq": 1,
                                    "dispatch_state": "sent",
                                }
                            )
                    finally:
                        if pump_thread is not None:
                            pump_thread.join(timeout=5.0)
                        if mirror_fh is not None:
                            with suppress(OSError):
                                mirror_fh.flush()
                            mirror_fh.close()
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
