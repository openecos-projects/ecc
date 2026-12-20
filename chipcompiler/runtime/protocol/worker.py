"""The one-shot step worker wire versions and parent execution result."""

from dataclasses import dataclass

from chipcompiler.data.step.failure_types import FailureKind

PAYLOAD_SCHEMA_VERSION = 2
RESULT_SCHEMA_VERSION = 1
_RESULT_NAME = "step-worker.v1.json"
STEP_WORKER_MODULE = "chipcompiler.engine.step.process"


@dataclass(frozen=True)
class StepExecutionResult:
    error: str | None
    elapsed_seconds: float
    peak_memory_mb: float
    runtime: str
    resource_observation: dict | None = None
    #: What kind of failure ``error`` is; a tool error when not given.
    error_kind: FailureKind | None = None
    substage: str | None = None
    structured_error: dict[str, object] | None = None
    publication_degraded: bool = False
    diagnostics: tuple[dict[str, object], ...] = ()
    arbitration: dict[str, object] | None = None
