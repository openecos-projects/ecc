"""Inputs and application operations needed by the diagnostic workflows."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.diagnostics.core.findings import Checks
from chipcompiler.project.config import ProjectConfig


class WorkspaceContext(Protocol):
    @property
    def project_dir(self) -> str: ...
    @property
    def project_state(self) -> str | None: ...
    @property
    def run_dir(self) -> str: ...
    @property
    def run_id(self) -> str | None: ...
    @property
    def config(self) -> ProjectConfig | None: ...
    @property
    def config_error(self) -> str | None: ...
    @property
    def manifest_error(self) -> str | None: ...
    @property
    def no_wait(self) -> bool: ...


Steps = Sequence[PlannedStep | WorkspaceStep]


class ResourceChecks(Protocol):
    def whitespace_path_problem(
        self, cfg: None, flow_config: None, path: str, *, selected_steps: Steps
    ) -> str | None: ...

    def tool_issues(self, selected_steps: Steps, *, static: bool) -> list[dict]: ...

    def config_issues(self, workspace: Workspace, selected_steps: Steps) -> list[dict]: ...

    def pdk_issues(
        self, pdk: object, step_names: list[str], *, rcx_config_path: Path | None = None
    ) -> list[dict]: ...

    def pdk_issues_for_config(
        self, cfg: ProjectConfig | None, step_names: list[str]
    ) -> list[dict]: ...

    def pdk_consumers(self, component: str) -> frozenset[str]: ...


@dataclass(frozen=True)
class Inspection:
    resources: ResourceChecks
    steps: Callable[[Workspace], Iterable[tuple[FlowStepEntry, WorkspaceStep | None]]]
    hierarchy: Callable[[Checks, Workspace], None]


@dataclass(frozen=True)
class CreateRequest:
    workspace: str
    path: str | None
    from_step: str | None
    to_step: str | None
    preset: str | None
    skip: tuple[str, ...]
    insert: tuple[str, ...]
    param_set: tuple[str, ...]


@dataclass(frozen=True)
class ForkRequest:
    workspace: str | None
    target_workspace: str | None
    from_step: str | None
    to_step: str | None
    bounded: bool | None = None


class MutationResult(Protocol):
    @property
    def records(self) -> tuple[dict, ...]: ...
    @property
    def exit_code(self) -> int: ...


Context = TypeVar("Context", bound=WorkspaceContext)


@dataclass(frozen=True)
class RepairOperations(Generic[Context]):
    rebuild_context: Callable[[], Context]
    workspace_context: Callable[[Context, str, str], Context]
    doctor: Callable[[Context], MutationResult]
    reconcile: Callable[[Context], MutationResult]
    refresh: Callable[[Context], MutationResult]
    fork: Callable[[Context, str, str, dict[str, object]], MutationResult]
    revision: Callable[[str], int]
    apply_parameters: Callable[[str, int, dict[str, object], tuple[str, ...]], object]
