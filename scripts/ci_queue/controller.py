"""Approve GitHub environment gates without occupying an Actions runner."""

import json
import logging
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ENVIRONMENT = "ci-pr-queue"
WORKFLOW = "ci.yml"
LIMIT_VARIABLE = "CI_MAX_ACTIVE_PRS"
ACTIVE_STATUSES = ("requested", "queued", "pending", "waiting", "in_progress")
RunKey = tuple[int, int]


def record(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError("Expected a JSON object")
    return value


def records(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValueError("Expected a JSON array")
    return [record(item) for item in value]


def integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("Expected an integer")
    return value


def text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected a string")
    return value


@dataclass(frozen=True)
class Run:
    id: int
    attempt: int
    queued_at: str
    status: str

    @property
    def key(self) -> RunKey:
        return self.id, self.attempt

    @classmethod
    def parse(cls, value: object) -> "Run":
        data = record(value)
        if data["event"] != "pull_request":
            raise ValueError("Refusing to manage a non-PR run")
        return cls(
            integer(data["id"]),
            integer(data["run_attempt"]),
            text(data["run_started_at"] or data["created_at"]),
            text(data["status"]),
        )


@dataclass(frozen=True)
class Gate:
    environment_id: int
    can_approve: bool


class GitHub:
    def __init__(self, repository: str):
        self.repository = repository
        self.prefix = f"repos/{repository}"

    def api(self, path: str, body: dict[str, object] | None = None) -> object:
        command = ["gh", "api", "--hostname", "github.com", f"{self.prefix}/{path}"]
        if body is not None:
            command += ["--method", "POST", "--input", "-"]
        result = subprocess.run(
            command,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=45,
        )
        return json.loads(result.stdout) if result.stdout.strip() else None

    def limit(self) -> int:
        value = int(text(record(self.api(f"actions/variables/{LIMIT_VARIABLE}"))["value"]))
        if value < 1:
            raise ValueError(f"{LIMIT_VARIABLE} must be positive")
        return value

    def active_runs(self) -> dict[RunKey, Run]:
        def fetch(status: str) -> list[Run]:
            runs = []
            page = 1
            while True:
                response = record(
                    self.api(
                        f"actions/workflows/{WORKFLOW}/runs?event=pull_request"
                        f"&status={status}&per_page=100&page={page}"
                    )
                )
                # Filtered Actions searches stop at 1000; never treat a partial
                # list as available capacity.
                if integer(response["total_count"]) >= 1000:
                    raise RuntimeError("Active run search reached GitHub's 1000-result limit")
                batch = records(response["workflow_runs"])
                runs.extend(Run.parse(item) for item in batch)
                if len(batch) < 100:
                    return runs
                page += 1

        with ThreadPoolExecutor(max_workers=len(ACTIVE_STATUSES)) as pool:
            batches = pool.map(fetch, ACTIVE_STATUSES)
            return {run.key: run for batch in batches for run in batch}

    def run(self, run_id: int) -> Run:
        return Run.parse(self.api(f"actions/runs/{run_id}"))

    def gate(self, run_id: int) -> Gate | None:
        pending = records(self.api(f"actions/runs/{run_id}/pending_deployments"))
        for item in pending:
            environment = record(item["environment"])
            if environment["name"] == ENVIRONMENT:
                allowed = item["current_user_can_approve"]
                if type(allowed) is not bool:
                    raise ValueError("Missing approval permission in pending deployment")
                return Gate(integer(environment["id"]), allowed)
        return None

    def approve(self, run_id: int, gate: Gate) -> None:
        if not gate.can_approve:
            raise RuntimeError(f"Local gh user cannot approve CI run {run_id}")
        self.api(
            f"actions/runs/{run_id}/pending_deployments",
            {
                "environment_ids": [gate.environment_id],
                "state": "approved",
                "comment": "Admitted by the server-side FIFO PR CI queue.",
            },
        )


class State:
    def __init__(self, directory: Path, repository: str):
        self.path = directory / "admitted.json"
        self.repository = repository

    def load(self) -> set[RunKey]:
        if not self.path.exists():
            return set()
        data = record(json.loads(self.path.read_text()))
        if data["repository"] != self.repository:
            raise ValueError("State directory belongs to another repository")
        return {
            (integer(item["run_id"]), integer(item["attempt"]))
            for item in records(data["admitted"])
        }

    def save(self, admitted: set[RunKey]) -> None:
        data = {
            "repository": self.repository,
            "admitted": [
                {"run_id": run_id, "attempt": attempt} for run_id, attempt in sorted(admitted)
            ],
        }
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def admissions(
    runs: dict[RunKey, Run], gates: dict[RunKey, Gate], admitted: set[RunKey], limit: int
) -> list[Run]:
    """Continue admitted workflows first, then fill free slots oldest first."""
    occupied = (runs.keys() - gates.keys()) | admitted
    waiting = sorted(
        (runs[key] for key in gates.keys() - admitted),
        key=lambda run: (run.queued_at, run.id),
    )
    continuing = sorted((runs[key] for key in gates.keys() & admitted), key=lambda run: run.id)
    return continuing + waiting[: max(0, limit - len(occupied))]


def tick(github: GitHub, state: State, *, dry_run: bool = False) -> dict[str, object]:
    limit = github.limit()
    runs = github.active_runs()
    admitted = state.load()
    reconciled = set()
    # Keep reservations until authoritative completion, even if list-runs
    # briefly omits an approval or an in-flight transition.
    for key in admitted:
        current = github.run(key[0])
        if current.key == key and current.status != "completed":
            runs[key] = current
            reconciled.add(key)
        else:
            runs.pop(key, None)
    if reconciled != admitted and not dry_run:
        state.save(reconciled)
    admitted = reconciled

    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = pool.map(github.gate, (run.id for run in runs.values()))
        gates = {
            run.key: gate
            for run, gate in zip(runs.values(), pending, strict=True)
            if gate is not None
        }

    selected = admissions(runs, gates, admitted, limit)
    summary = {
        "limit": limit,
        "occupied": len((runs.keys() - gates.keys()) | admitted),
        "waiting": len(gates.keys() - admitted),
        "selected": [list(run.key) for run in selected],
        "dry_run": dry_run,
    }
    logging.info("queue %s", json.dumps(summary, sort_keys=True))
    for run in selected:
        if dry_run:
            continue
        # Recheck the attempt and gate just before approving. Partial reruns
        # must acquire their own slot rather than reuse an old reservation.
        current = github.run(run.id)
        if current.key != run.key or current.status == "completed":
            continue
        gate = github.gate(run.id)
        if gate is None:
            continue
        if not gate.can_approve:
            raise RuntimeError(f"FIFO head {run.id} cannot be approved by this gh user")
        admitted.add(run.key)
        state.save(admitted)
        github.approve(run.id, gate)
        logging.info("approved run=%s attempt=%s", run.id, run.attempt)
    return summary
