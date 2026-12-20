"""Best-effort Linux resource facts with explicit execution attribution limits."""

import os
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from chipcompiler.diagnostics.core.pressure import classify_kill_oom as classify_kill_oom
from chipcompiler.project.runtime_processes import boot_id, host_id

_PROC = Path("/proc")
_CGROUP = Path("/sys/fs/cgroup")
_INTERVAL_SECONDS = 0.2


@dataclass(frozen=True)
class _Pressure:
    group: Path | None
    events: dict[str, int]
    available_mb: float | None

    @classmethod
    def read(cls, pid: int) -> "_Pressure":
        available = None
        group = None
        events = {}
        try:
            for line in (_PROC / "meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) / 1024
                    break
        except (OSError, ValueError, IndexError):
            pass
        try:
            try:
                membership = (_PROC / str(pid) / "cgroup").read_text()
            except FileNotFoundError:
                membership = (_PROC / "self/cgroup").read_text()
            for line in membership.splitlines():
                if line.startswith("0::/"):
                    relative = Path(line[4:].lstrip("/"))
                    if ".." not in relative.parts:
                        group = _CGROUP / relative
                        counters = (group / "memory.events").read_text().splitlines()
                        events = {k: int(v) for k, v in (row.split() for row in counters)}
                    break
        except (OSError, ValueError):
            pass
        return cls(group, events, available)

    def changes(self, initial: "_Pressure | None") -> dict[str, int | float]:
        facts: dict[str, int | float] = {}
        if self.available_mb is not None:
            facts["mem_available_mb_at_exit"] = self.available_mb
        # A fallback to the parent cgroup is comparable only for the same group.
        if initial and initial.group == self.group:
            for counter, key in (("oom_kill", "oom_kill_delta"), ("oom", "oom_event_delta")):
                if counter in self.events and counter in initial.events:
                    delta = self.events[counter] - initial.events[counter]
                    if delta >= 0:
                        facts[key] = delta
        return facts


def _stat(pid: int) -> tuple[str, int, int]:
    raw = (_PROC / str(pid) / "stat").read_text(encoding="ascii")
    fields = raw[raw.rfind(")") + 2 :].split()
    return fields[19], int(fields[1]), max(0, int(fields[21])) * os.sysconf("SC_PAGE_SIZE")


def new_attempt_id() -> str:
    return f"step-attempt-{uuid4().hex}"


class ResourceObservation:
    def __init__(
        self,
        pid: int,
        *,
        attempt_id: str,
        isolated: bool,
        step: str,
        tool: str,
        resource_domain_exclusive: bool = False,
        victim_identity_verified: bool = False,
    ):
        self.pid = pid
        self.isolated = isolated
        self.resource_domain_exclusive = resource_domain_exclusive
        self.victim_identity_verified = victim_identity_verified
        self.step = step
        self.tool = tool
        self.attempt_id = attempt_id
        self.started_at = datetime.now(UTC).isoformat()
        self.started = time.monotonic()
        self.start_id = None
        self.boot_id = None
        self.host_id = None
        self.peak_rss_bytes = None
        self.samples = 0
        self.missed_processes = 0
        self.error = None
        self.stop_event = Event()
        self.initial_pressure: _Pressure | None = None
        self.thread = None

    def start(self) -> None:
        self.initial_pressure = _Pressure.read(self.pid)
        try:
            self.start_id, _parent, _rss = _stat(self.pid)
            self.boot_id = boot_id()
            self.host_id = host_id()
            self.sample()
            self.thread = Thread(target=self._monitor, daemon=True)
            self.thread.start()
        except (OSError, ValueError, IndexError, RuntimeError) as exc:
            self.error = str(exc) or type(exc).__name__

    def sample(self) -> None:
        try:
            identity, _parent, _rss = _stat(self.pid)
            if identity != self.start_id:
                self.error = "Root PID identity changed"
                return
        except FileNotFoundError:
            return
        total = 0
        pending: list[tuple[int, int | None]] = [(self.pid, None)]
        visited = set()
        while pending and not self.stop_event.is_set():
            pid, expected_parent = pending.pop()
            if pid in visited:
                continue
            visited.add(pid)
            try:
                identity, parent, rss = _stat(pid)
                if (pid == self.pid and identity != self.start_id) or (
                    expected_parent is not None and parent != expected_parent
                ):
                    self.missed_processes += 1
                    continue
                total += rss
                tasks = _PROC / str(pid) / "task"
                for task in tasks.iterdir():
                    try:
                        children = (task / "children").read_text(encoding="ascii").split()
                    except FileNotFoundError:
                        continue
                    pending.extend((int(child), pid) for child in children)
            except FileNotFoundError:
                self.missed_processes += 1
            except (OSError, ValueError, IndexError) as exc:
                self.missed_processes += 1
                self.error = str(exc) or type(exc).__name__
        if total > 0:
            self.peak_rss_bytes = max(self.peak_rss_bytes or 0, total)
            self.samples += 1

    def _monitor(self) -> None:
        while not self.stop_event.wait(_INTERVAL_SECONDS):
            try:
                self.sample()
            except (OSError, ValueError, IndexError, RuntimeError) as exc:
                self.error = str(exc) or type(exc).__name__

    def finish(self) -> dict:
        self.stop_event.set()
        if self.thread is not None and self.thread.ident is not None:
            self.thread.join(timeout=2)
            if self.thread.is_alive():
                self.error = "Resource sampler did not stop before finalization"
        reason = self.error
        if self.samples == 0:
            status = "unavailable"
            reason = reason or "Process RSS could not be sampled"
        elif not self.isolated or self.missed_processes or self.error:
            status = "partial"
            reason = reason or (
                "Shared process tree includes other work"
                if not self.isolated
                else "Some processes disappeared or could not be observed"
            )
        else:
            status = "available"
        return {
            **_Pressure.read(self.pid).changes(self.initial_pressure),
            "schema_version": 1,
            "kind": "ecc-step-resource-observation",
            "attempt_id": self.attempt_id,
            "step": self.step,
            "tool": self.tool,
            "started_at": self.started_at,
            "finished_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": max(0.0, time.monotonic() - self.started),
            "root_pid": self.pid,
            "process_start_id": self.start_id,
            "host_id": self.host_id,
            "boot_id": self.boot_id,
            "logical_cpu_count": os.cpu_count(),
            "peak_rss_bytes": self.peak_rss_bytes,
            "sample_count": self.samples,
            "sample_interval_seconds": _INTERVAL_SECONDS,
            "missed_processes": self.missed_processes,
            "method": "linux_proc_stat_rss_sum",
            "scope": "isolated_worker_process_tree" if self.isolated else "shared_process_tree",
            "process_tree_isolated": bool(self.isolated),
            "resource_domain_exclusive": bool(self.resource_domain_exclusive),
            "victim_identity_verified": bool(self.victim_identity_verified),
            "evidence_complete": status == "available" and self.error is None,
            "frozen": bool(getattr(sys, "frozen", False)),
            "status": status,
            "reason": reason,
            "limitations": [
                "OOM event counters cover all processes in the worker cgroup",
                "Sampled RSS may miss short peaks and double-count shared pages",
                "Elapsed time covers the tool and observation, excluding the rest of the flow",
                "Shared process measurements cannot be attributed to one step",
            ],
        }


def start_observation(
    pid: int,
    *,
    attempt_id: str,
    isolated: bool,
    step: str,
    tool: str,
    resource_domain_exclusive: bool = False,
    victim_identity_verified: bool = False,
) -> ResourceObservation:
    observation = ResourceObservation(
        pid,
        attempt_id=attempt_id,
        isolated=isolated,
        step=step,
        tool=tool,
        resource_domain_exclusive=resource_domain_exclusive,
        victim_identity_verified=victim_identity_verified,
    )
    observation.start()
    return observation
