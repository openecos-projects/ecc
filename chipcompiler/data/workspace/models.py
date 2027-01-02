"""In-memory workspace, design and flow records."""

from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.utility import Logger

from ..flow.document import FlowDocument, FlowStepEntry, load_flow_document
from ..parameter import Parameters
from ..pdk import PDK
from ..types import StepBaseEnum
from .layout import WorkspaceStepBase

# The shared step type used as the annotation/constructor across the codebase.
WorkspaceStep = WorkspaceStepBase


@dataclass
class OriginDesign:
    """
    Dataclass for original design information
    """

    name: str = ""  # design name
    top_module: str = ""  # top module name
    origin_def: Path | None = None  # original def file path
    origin_verilog: Path | None = None  # original verilog file path
    golden_verilog: Path | None = None  # optional external golden netlist for LEC
    input_filelist: Path | None = None  # input filelist for synthesis


@dataclass
class Flow:
    """
    Dataclass for design flow
    """

    path: Path | None = None  # flow file path
    data: FlowDocument = field(default_factory=lambda: FlowDocument())  # flow steps
    read_only: bool = False

    def steps(self) -> list[FlowStepEntry]:
        data = self.data
        if not data and self.path is not None:
            self.data = load_flow_document(self.path)
            data = self.data
        raw_steps = data.get("steps", [])
        if not isinstance(raw_steps, list):
            return []
        return [step for step in raw_steps if isinstance(step, dict)]

    def get_step(self, name: str | StepBaseEnum, tool: str | None = None) -> FlowStepEntry | None:
        step_name = str(name)
        for step in self.steps():
            if step.get("name") != step_name:
                continue
            if tool is None or step.get("tool") == tool:
                return step
        return None

    def has_step(self, name: str | StepBaseEnum, tool: str | None = None) -> bool:
        return self.get_step(name, tool) is not None


@dataclass
class Workspace:
    """
    Dataclass for workspace information
    """

    directory: Path  # workspace directory
    design: OriginDesign = field(default_factory=OriginDesign)  # original design info
    pdk: PDK = field(default_factory=PDK)  # pdk information
    parameters: Parameters = field(default_factory=Parameters)  # design parameters
    flow: Flow = field(default_factory=Flow)  # design flow for this workspace
    config: dict[str, Path] = field(default_factory=dict)  # workspace-level config paths

    # logger
    logger: Logger = field(default_factory=Logger)  # logger for this workspace

    # Direct config values to restore once, inside the next refresh transaction.
    pending_config_resets: dict[str, object] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    # Mesh resets select the final IO mode's defaults, not a fixed value at unset time.
    _pending_pdn_resets: set[str] = field(
        default_factory=set, init=False, repr=False, compare=False
    )

    # Transient observer installed while a step runs; not part of the
    # persisted workspace document.
    _runtime_publication_degraded: bool = field(default=False, repr=False, compare=False)
    _runtime_flow_observer: object | None = field(default=None, repr=False, compare=False)
