"""Worker operations supplied by the tool adapter or the public Python entry point."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from chipcompiler.data.step.metrics import StepMetrics
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep


class Geometry(Protocol):
    def replay_geometry(self) -> str: ...


class CaptureDatabase(Protocol):
    @property
    def ecc(self) -> Geometry: ...
    def feature_sammry(self, json_path: Path | str) -> object: ...
    def close(self) -> None: ...


OpenDatabase = Callable[[Workspace, WorkspaceStep], CaptureDatabase | None]
InputGeometryResolver = Callable[[Workspace, WorkspaceStep], Path | None]
SpefReader = Callable[[Path], list[Path]]


@dataclass(frozen=True)
class NativeCapture:
    create_db_engine: OpenDatabase
    build_metrics_db: Callable[[Workspace, EccStep], dict]
    save_qor_metrics: Callable[[Workspace, EccStep, StepMetrics], bool]


NativeProvider = Callable[[], NativeCapture]

# The package entry point binds these lazily for direct Python callers.
default_native: NativeProvider
default_input_geometry: InputGeometryResolver
default_spefs: SpefReader
