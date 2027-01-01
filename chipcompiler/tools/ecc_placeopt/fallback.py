"""PlaceOpt Strict 9-Predicate Persistent CAS Single GPU->CPU Fallback Policy (§1.4)."""

import json
import os
from pathlib import Path
from typing import Any

from chipcompiler.runtime.spi.tool import (
    BoundCapabilities,
    FallbackProposal,
    ResolvedFailure,
)


class PlaceOptFallbackPolicy:
    """Proposes the sole allowed 1-time GPU->CPU fallback iff ALL 9 predicates hold.

    All 9 mandatory intersection predicates (§1.4):
      1. tool_id in {"placeopt", "ecc-placeopt"}
      2. phase == "gpu_initialization"
      3. trusted_typed_gpu_failure is True
      4. solver_started is False
      5. independent_native_crash is False
      6. kernel_oom_killed is False
      7. effective_stop is False
      8. fallback_already_used is False
      9. budget_and_deadline_available is True
    """

    def propose(
        self,
        failure: ResolvedFailure,
        capabilities: BoundCapabilities,
    ) -> FallbackProposal | None:
        if failure.tool_id not in {"placeopt", "ecc-placeopt"}:
            return None
        if failure.phase != "gpu_initialization":
            return None
        if not failure.trusted_typed_gpu_failure:
            return None
        if failure.solver_started:
            return None
        if failure.independent_native_crash:
            return None
        if failure.kernel_oom_killed:
            return None
        if failure.effective_stop:
            return None
        if capabilities.fallback_already_used:
            return None
        if not capabilities.budget_and_deadline_available:
            return None
        if "cpu" not in capabilities.available_backends:
            return None

        return FallbackProposal(
            target_backend="cpu",
            reason=(
                "Verified pre-solver CUDA/GPU initialization failure; "
                "1-time CPU fallback authorized."
            ),
            slot_key=(failure.root_execution_id, failure.step_id, "gpu_to_cpu"),
            preserved_impact="degraded",
        )


class PersistentFallbackSlotStore:
    """R4 atomic persistent CAS slot store preventing double fallback across restarts/workers."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = state_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    def _slot_path(self, slot_key: tuple[str, str, str]) -> Path:
        root_exec, step_id, kind = slot_key
        safe = f"{root_exec}__{step_id}__{kind}".replace("/", "_")
        return self._dir / f"fallback_slot_{safe}.json"

    def is_consumed(self, slot_key: tuple[str, str, str]) -> bool:
        return self._slot_path(slot_key).is_file()

    def try_acquire_slot(
        self,
        proposal: FallbackProposal,
        *,
        new_attempt_id: str,
        original_failure_attempt_id: str,
    ) -> bool:
        """Atomically create the persistent CAS slot using O_CREAT | O_EXCL.

        Returns True strictly once for a given `(root_execution_id, step_id, gpu_to_cpu)`.
        """
        path = self._slot_path(proposal.slot_key)
        payload: dict[str, Any] = {
            "schema_version": 1,
            "slot_key": list(proposal.slot_key),
            "target_backend": proposal.target_backend,
            "preserved_impact": proposal.preserved_impact,
            "new_attempt_id": new_attempt_id,
            "original_failure_attempt_id": original_failure_attempt_id,
            "reason": proposal.reason,
        }
        raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        try:
            # P1-N08: Full write loop handling short writes + file fsync + parent dir fsync.
            written = 0
            while written < len(raw):
                n = os.write(fd, raw[written:])
                if n <= 0:
                    raise OSError("short write while persisting PlaceOpt CAS fallback slot")
                written += n
            os.fsync(fd)
        except Exception:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise
        os.close(fd)
        dir_fd = os.open(self._dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return True


def cpu_staging_dir(staging: Path, attempt_id: str) -> Path:
    name = f"{attempt_id}_cpu_fallback"
    if Path(name).name != name:
        raise ValueError("Invalid PlaceOpt attempt ID")
    return staging.parent / name


def cpu_arguments(argv: tuple[str, ...], staging: Path, cpu_staging: Path) -> tuple[str, ...]:
    """Move every output into the CPU attempt, keeping immutable inputs unchanged."""
    result = list(argv)
    outputs = {
        "--output-def",
        "--output-verilog",
        "--telemetry-json",
        "--result-dir",
        "--ppa",
        "--progress-jsonl",
        "--clock-tree-out-dir",
        "--geometry-snapshot-dir",
        "--geometry-thumbnail",
        "--checkpoint-dir",
        "--rt-temp-dir",
        "--cts-work-dir",
        "--macro-tcl",
    }
    for index, arg in enumerate(argv[:-1]):
        if arg in outputs:
            path = Path(argv[index + 1])
            if path.is_relative_to(staging):
                result[index + 1] = str(cpu_staging / path.relative_to(staging))
    return tuple(result)
