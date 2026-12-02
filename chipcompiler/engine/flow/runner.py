#!/usr/bin/env python

import logging
import time
from collections.abc import Callable, Sequence
from copy import deepcopy

from chipcompiler.data import (
    ADVISORY_FLOW_STEPS,
    DEFAULT_MAX_PARALLEL_STEPS,
    LEC_STEP_TOOLS,
    FlowStepCategory,
    StateEnum,
    ToolName,
    WorkspaceStep,
    is_finished_step_state,
    log_flow,
)
from chipcompiler.data.flow.ledger import ledger_lock, validate_transition
from chipcompiler.data.flow.policy import (
    analysis_wave_end,
    explicit_input_step,
    is_lec_record,
    ledger_category,
)
from chipcompiler.data.step.failure import (
    FailureKind,
    StepFailure,
    checklist_gate_failure,
    step_failure,
)
from chipcompiler.data.step.notices import TARGET_DENSITY_IGNORED, log_notices
from chipcompiler.engine import EngineDB
from chipcompiler.engine.flow.completion import (
    finalize_interrupted_subflow as _finalize_interrupted_subflow,
)
from chipcompiler.engine.flow.completion import (
    refresh_qor_report as _refresh_qor_report,
)
from chipcompiler.engine.flow.completion import (
    refresh_signoff_checklist as _refresh_signoff_checklist,
)
from chipcompiler.engine.flow.completion import (
    reset_unfinished_terminal_state as _reset_unfinished_terminal_state,
)
from chipcompiler.engine.flow.completion import save_step_qor_facts as _save_step_qor_facts
from chipcompiler.engine.flow.completion import sync_step_checklist as _sync_step_checklist
from chipcompiler.engine.flow.workspace import FlowWorkspace
from chipcompiler.engine.memory import read_memory_status
from chipcompiler.engine.observers import (
    WaveObserver,
    notify_flow_observer,
    notify_step_completed,
    notify_subflow_stages,
    raise_if_cancelled,
)
from chipcompiler.engine.step.execution import (
    STEP_WORKER_MODULE,
    StepExecutionResult,
    execute_tool_step,
    record_tool_failure,
)
from chipcompiler.engine.wave import run_wave
from chipcompiler.params.evidence import is_untouched_default
from chipcompiler.utility.tool_log import LogMark

logger = logging.getLogger(__name__)

#: Analysis-wave memory policy: fallback step estimate, minimum estimate,
#: available-memory reserve fraction and observed-peak multiplier. The worker
#: cap is ``EngineFlow.max_parallel_steps``.
_CHECKER_DEFAULT_STEP_MB = 1024.0
_CHECKER_MIN_STEP_MB = 4096.0
_CHECKER_MIN_RESERVE_MB = 1024.0
_CHECKER_MEMORY_RESERVE_FRACTION = 0.20
_CHECKER_OBSERVED_MEMORY_FACTOR = 1.5


def _stops_flow(step: WorkspaceStep, state: StateEnum) -> bool:
    """Whether *step* ending in *state* stops the flow.

    An Incomplete step is an infrastructure or check failure and blocks the
    flow, except an advisory step's, whose result the flow reports and passes.
    """
    if state == StateEnum.Imcomplete:
        return step.name not in ADVISORY_FLOW_STEPS
    return state not in {StateEnum.Success, StateEnum.Skipped}


class EngineFlow(FlowWorkspace):
    step_worker_module = STEP_WORKER_MODULE
    #: Most independent analysis steps one run executes at once.
    max_parallel_steps: int = DEFAULT_MAX_PARALLEL_STEPS

    def __init__(self, workspace: Workspace, engine_db: EngineDB | None = None):
        self.workspace = workspace
        self.workspace_steps = []
        self.engine_db = engine_db  # db engine for this flow

        if self.workspace is not None:
            self.load()

    def build_default_steps(self):
        """Seed the canonical rtl2gds chain (test helper; the CLI/GUI paths
        resolve their own target and policy before seeding)."""
        from chipcompiler.rtl2gds import build_rtl2gds_flow

        steps = [
            self.init_flow_step(step, tool, state, index=index)
            for index, (step, tool, state) in enumerate(build_rtl2gds_flow(), start=1)
        ]

        self.workspace.flow.data = {"steps": steps}

        self.save()

    def has_init(self):
        return self.workspace is not None and len(self.workspace.flow.data.get("steps", [])) > 0

    def init_flow_step(
        self,
        step: StepBaseEnum | str,
        tool: str,
        state: str | StateEnum,
        info: dict | None = None,
        category: str | FlowStepCategory = FlowStepCategory.PNR,
        input_step: str | None = None,
        *,
        index: int | None = None,
    ) -> FlowStepEntry:
        """A new ledger record; *index* prefixes its step directory when given."""
        step_value = str(step)
        state_value = str(state)
        if (
            category == FlowStepCategory.PNR
            and default_flow_step_category(step) == FlowStepCategory.CHECKER
        ):
            category = FlowStepCategory.CHECKER
        category_value = str(category)
        result: FlowStepEntry = {
            "name": step_value,  # step name
            "tool": tool,  # eda tool name
            "category": category_value,
            "state": state_value,  # step state
            "directory": new_step_directory(step_value, tool, index=index),
            "runtime": "",  # step run time
            "peak memory (mb)": 0,  # step peak memory
            "info": info or {},  # step additional infomation
        }
        if input_step:
            result["input_step"] = input_step
        return result

    def add_step(
        self,
        step: StepBaseEnum | str,
        tool: str,
        state: str | StateEnum,
        info: dict | None = None,
        category: str | FlowStepCategory = FlowStepCategory.PNR,
        input_step: str | None = None,
    ) -> None:
        steps = self.workspace.flow.data.get("steps", [])
        steps.append(
            self.init_flow_step(
                step,
                tool,
                state,
                info=info,
                category=category,
                input_step=input_step,
                index=next_step_index(steps),
            )
        )

        self.workspace.flow.data = {"steps": steps}

        self.save()

    def load(self) -> bool:
        """
        load flow config json from workspace
        """
        flow = self.workspace.flow
        if not flow.path:
            flow.data = {}
            return False
        # Read and replace under the ledger lock so no concurrent save lands
        # between them and is dropped from memory.
        with ledger_lock(flow):
            flow.data = load_flow_document(flow.path)
            return len(flow.data.get("steps", [])) > 0

    def save(self) -> bool:
        """
        save flow to workspace json
        """
        from chipcompiler.data.flow.ledger import save_ledger

        return save_ledger(self.workspace.flow)

    def get_step(self, name: str, tool: str) -> FlowStepEntry | None:
        return self.workspace.flow.get_step(name, tool)

    def get_workspace_step(self, name: str) -> WorkspaceStep | None:
        for workspace_step in self.workspace_steps:
            if workspace_step.name == name:
                return workspace_step

        return None

    def check_state(self, name: str, tool: str, state: str | StateEnum):
        """
        return True if step state has been set
        """
        step = self.get_step(name, tool)
        state_value = str(state)
        return step is not None and step.get("state") == state_value

    def set_state(
        self,
        name: str,
        tool: str,
        state: str | StateEnum,
        runtime: str | None = None,
        peak_memory: float | None = None,
        *,
        clear_runtime_operation: bool = False,
    ) -> bool:
        from chipcompiler.data.flow.ledger import set_flow_state

        return set_flow_state(
            self.workspace.flow,
            name,
            tool,
            state,
            runtime,
            peak_memory,
            clear_runtime_operation=clear_runtime_operation,
            persist=self.save,
        )

    def clear_states(self) -> bool:
        from chipcompiler.data.flow.ledger import clear_flow_states

        return clear_flow_states(self.workspace.flow, persist=self.save)

    def is_flow_success(self):
        """
        check all steps success
        """
        from chipcompiler.data import StateEnum

        for step in self.workspace.flow.data.get("steps", []):
            if step["state"] != StateEnum.Success.value:
                return False

        return True

    @staticmethod
    def _is_placement_only_step(workspace_step: WorkspaceStep) -> bool:
        return (
            workspace_step.name == StepEnum.PLACEMENT.value
            and workspace_step.tool == ToolName.DREAMPLACE
            and any(
                item.get("name") == "run placement"
                and item.get("info", {}).get("placement_only") is True
                for item in (workspace_step.subflow.steps or [])
                if isinstance(item, dict)
            )
        )

    def _should_save_layout_image(self) -> bool:
        return True

    def check_step_result(self, workspace_step: WorkspaceStep):
        """
        check step output exist
        """

        success = False
        output = workspace_step.output
        # HARDEN/RCX/GDS results live on the place-and-route (ecc) output leaves.
        ecc_output = output if isinstance(output, EccOutput) else None
        if self._is_placement_only_step(workspace_step):
            return bool(os.path.exists(output.def_ or "") and os.path.exists(output.verilog or ""))
        if workspace_step.tool in LEC_STEP_TOOLS:
            from chipcompiler.tools.lec_result import lec_result_is_proven

            step_input = workspace_step.input
            return lec_result_is_proven(
                output.json,
                golden_verilog=getattr(step_input, "golden_verilog", None),
                gate_verilog=getattr(step_input, "gate_verilog", None),
            )
        match workspace_step.name:
            case StepEnum.SYNTHESIS.value:
                if os.path.exists(output.verilog or ""):
                    success = True
            case StepEnum.HARDEN.value:
                if (
                    ecc_output
                    and os.path.exists(ecc_output.lef or "")
                    and os.path.exists(ecc_output.lib or "")
                ):
                    success = True
            case StepEnum.LVS.value:
                if (
                    ecc_output
                    and os.path.exists(output.def_ or "")
                    and os.path.exists(output.verilog or "")
                    and os.path.exists(getattr(workspace_step.report, "step", None) or "")
                    and os.path.exists(getattr(workspace_step.feature, "step", None) or "")
                ):
                    success = True
            case StepEnum.RCX.value:
                spef_list = ecc_output.spef if ecc_output else []
                success = bool(spef_list) and all(
                    os.path.isfile(spef) and os.path.getsize(spef) > 0 for spef in spef_list
                )
            case (
                SkippableStepEnum.TIMING_OPT.value
                | SkippableStepEnum.DIFF_OPT.value
                | StepEnum.PREPLACE.value
                | StepEnum.DIFF_SIZING.value
            ):
                if os.path.exists(output.def_ or "") and os.path.exists(output.verilog or ""):
                    success = True
            case StepEnum.DEFVIEW.value:
                if ecc_output and os.path.exists(output.def_ or ""):
                    success = True
            case _:
                if os.path.exists(output.def_ or "") and os.path.exists(output.verilog or ""):
                    success = True
        if success and ecc_output and ecc_output.db:
            bundle = Path(ecc_output.db)
            if (
                bundle.suffix == ".edb"
                and not bundle.is_file()
                and not self._uses_openroad_placement_db(workspace_step)
            ):
                return False
        if success and workspace_step.name in _GEOMETRY_SNAPSHOT_STEPS:
            geometry_manifest = ecc_output.geometry_manifest if ecc_output else None
            # Geometry is an optional output selected by the builder. When
            # declared, its manifest is part of the success contract.
            return geometry_manifest is None or geometry_manifest.is_file()
        return success

    def collect_signoff_package(
        self,
        options: SignoffPackageOptions | None = None,
    ) -> SignoffPackageResult:
        """
        Collect harden-flow signoff resources from this flow workspace.
        """
        return SignoffPackageCollector(self.workspace).collect(options)

    def create_step_workspaces(
        self,
        *,
        executable_steps: set[str] | None = None,
        initialize_config: bool = True,
    ):
        """
        create all step workspaces

        executable_steps: names of the steps that will actually run. Only those
        steps verify tool dependencies; other steps are always built so the
        input/output chaining stays intact when a non-selected tool is absent.
        initialize_config: whether step factories may regenerate tool configs.
        """
        self.workspace_steps = []
        records = self.workspace.flow.data.get("steps", [])
        resolver = FlowInputResolver(records)
        synthesis_gate_verilog = ""
        synthesis_rtl: Path | None = None
        for index, step in enumerate(records):
            input_source = resolver.input_source(index)
            if input_source is None:
                # use the origin def and verilog in workspace for the first step.
                input_def = self.workspace.design.origin_def
                input_verilog = self.workspace.design.origin_verilog
                input_db = None
            else:
                # use the output def and verilog from last step.
                input_def = input_source.output.def_
                input_verilog = input_source.output.verilog
                input_db = input_source.output.db

            from chipcompiler.tools import create_step

            golden_verilog: Path | str | None = None
            if step["tool"] in LEC_STEP_TOOLS:
                step_info = step.get("info", {}) or {}
                explicit_golden = step_info.get("golden_verilog") or None
                if explicit_golden:
                    golden_verilog = explicit_golden
                elif input_source is None and self.workspace.design.golden_verilog is not None:
                    golden_verilog = self.workspace.design.golden_verilog
                elif (
                    input_source is not None
                    and input_source.name == StepEnum.SYNTHESIS.value
                    and inserted_step_kind(step["name"]) is not None
                ):
                    # lec@synthesis: the synthesized netlist against the RTL
                    # Synthesis read (kepler-formal SEC).
                    golden_verilog = synthesis_rtl
                elif (
                    step["name"] == SkippableStepEnum.POST_ROUTE_LEC.value
                    or inserted_step_kind(step["name"]) is not None
                ):
                    # The implemented netlist (filler's, or the inserted
                    # LEC's step's) against the synthesis one.
                    golden_verilog = (
                        self.workspace.design.golden_verilog
                        or synthesis_gate_verilog
                        or self.workspace.design.origin_verilog
                    )

            # create workspace step
            eda_step = create_step(
                workspace=self.workspace,
                step=step["name"],
                eda=step["tool"],
                input_def=input_def,
                input_verilog=input_verilog,
                input_db=input_db,
                golden_verilog=golden_verilog,
                step_directory=Path(self.workspace.directory) / recorded_step_directory(step),
                initialize_config=initialize_config,
                check_dependency=executable_steps is None or step["name"] in executable_steps,
            )
            # save workspace step
            if eda_step is not None:
                from chipcompiler.engine.step.chain import apply_info_spef_override

                apply_info_spef_override(step, eda_step)
                rcx_step = resolver.created_step(StepEnum.RCX.value)
                if (
                    rcx_step is not None
                    and eda_step.name == StepEnum.STA.value
                    and isinstance(eda_step.output, EccOutput)
                    and isinstance(rcx_step.output, EccOutput)
                ):
                    eda_step.output.spef = rcx_step.output.spef
                self.workspace_steps.append(eda_step)
                resolver.record(eda_step)
                if eda_step.name == StepEnum.SYNTHESIS.value:
                    from chipcompiler.tools.yosys.builder import synthesis_rtl as rtl_of

                    synthesis_gate_verilog = eda_step.output.verilog
                    synthesis_rtl = rtl_of(self.workspace, eda_step)
            else:
                self.set_state(name=step["name"], tool=step["tool"], state=StateEnum.Imcomplete)
                logger.error(
                    "Failed to create step workspace for %s (tool=%s); "
                    "step marked Incomplete, remaining steps will not be created",
                    step.get("name", step),
                    step.get("tool", "?"),
                )
                break

    def _uses_openroad_placement_db(self, workspace_step: WorkspaceStep) -> bool:
        if (
            workspace_step.name != StepEnum.PLACEMENT.value
            or workspace_step.tool != ToolName.DREAMPLACE
        ):
            return False
        from chipcompiler.tools.ecc_dreamplace.builder import effective_config_path
        from chipcompiler.utility import json_read

        config_path = effective_config_path(self.workspace, workspace_step)
        if config_path is None:
            return False

        return str(json_read(config_path).get("place_io_engine", "") or "").lower() == "openroad"

    def clear_db_engine_after_step(self, workspace_step: WorkspaceStep, state: StateEnum) -> None:
        _ = state
        from chipcompiler.tools.registry import tool_spec

        spec = tool_spec(workspace_step.tool)
        if spec is not None and spec.closes_db_after_step:
            engine_db = self.engine_db
            self.engine_db = None
            if engine_db is not None:
                close = getattr(engine_db, "close", None)
                if callable(close):
                    close()

    def timing_constraint_facts(self) -> dict:
        sdc_path = self.workspace.pdk.sdc
        if sdc_path is None:
            return {"availability": "missing_source"}

        digest = file_digest(sdc_path)
        if digest is None:
            return {"availability": "unreadable"}
        sha256, size_bytes = digest
        facts = {
            "availability": "available",
            "sha256": sha256,
            "size_bytes": size_bytes,
        }
        with suppress(ValueError):
            facts["target_frequency_mhz"] = clock_frequency(
                self.workspace.parameters.data.get("frequency_max")
            )
        return facts

    def save_step_flow_facts(
        self,
        workspace_step: WorkspaceStep,
        state: StateEnum,
        runtime_seconds: float,
        peak_memory_mb: float,
        timing_constraints: dict,
    ) -> bool:
        feature_path = getattr(workspace_step.feature, "step", None)
        if feature_path is None or feature_path == "":
            return False

        from chipcompiler.utility import JsonReadError, json_read_strict, json_write

        try:
            existing = json_read_strict(feature_path)
        except (FileNotFoundError, JsonReadError):
            existing = {}
        payload = existing if isinstance(existing, dict) else {}
        payload["run"] = {
            "state": state.value,
            "runtime_seconds": round(runtime_seconds, 3),
            "peak_memory_mb": round(peak_memory_mb, 3),
        }
        payload["constraints"] = {"sdc": timing_constraints}
        return json_write(file_path=feature_path, data=payload)

    def run_steps(
        self,
        *,
        rerun: bool = False,
        observer=None,
        require_full_ledger: bool = True,
        steps: Sequence[WorkspaceStep] | None = None,
        prepare_step: Callable[[WorkspaceStep], None] | None = None,
    ) -> bool:
        """
        run all flow steps, or the ordered subset *steps* of them

        The steps run wave by wave (see ``chipcompiler.engine.wave``): no step
        starts after a blocking failure, and the flow stops after the wave
        that had one.

        steps: created workspace steps to run, in flow order. A subset may start
        in the middle of an analysis wave or skip steps; the selected members
        of a wave still run in parallel. The ledger-completeness check does not
        apply to a subset.
        prepare_step: called with each step right before it runs, on the
        thread that runs it.
        require_full_ledger: verify at the end that every persisted ledger
        step had a workspace step. Callers that intentionally bind execution
        to a range narrower than the persisted ledger pass False.
        """

        try:
            return self._run_selection(
                self.workspace_steps if steps is None else list(steps),
                rerun=rerun,
                observer=observer,
                require_full_ledger=require_full_ledger and steps is None,
                prepare_step=prepare_step,
            )
        finally:
            # One table of the step states closes the run in the workspace log.
            log_flow(workspace=self.workspace)

    def _run_selection(
        self,
        selection: list[WorkspaceStep],
        *,
        rerun: bool,
        observer,
        require_full_ledger: bool,
        prepare_step: Callable[[WorkspaceStep], None] | None,
    ) -> bool:
        index = 0
        while index < len(selection):
            end = self._analysis_wave_end(selection, index)
            outcomes = self._run_wave(
                selection[index:end], rerun=rerun, observer=observer, prepare_step=prepare_step
            )
            if any(state is None or _stops_flow(step, state) for step, state in outcomes):
                return False
            for step, state in outcomes:
                if state == StateEnum.Imcomplete:
                    self.workspace.logger.warning(
                        "[FLOW] advisory step %s is incomplete; continuing flow", step.name
                    )
            index = end

        total_steps = len(self.workspace.flow.data.get("steps", []))
        if require_full_ledger and len(self.workspace_steps) < total_steps:
            self.workspace.logger.error(
                "Flow incomplete: %d of %d steps were created; remaining steps could not be set up",
                len(self.workspace_steps),
                total_steps,
            )
            return False

        return True

    def _is_checker_step(self, workspace_step: WorkspaceStep) -> bool:
        flow_step = self.get_step(workspace_step.name, workspace_step.tool)
        if flow_step is None:
            return False
        return ledger_category(flow_step) == FlowStepCategory.CHECKER

    def _analysis_wave_end(self, steps: Sequence[WorkspaceStep], index: int) -> int:
        """The end (exclusive) in *steps* of the analysis wave of *steps[index]*.

        *steps* are created steps in flow order, all of them or a selection of
        them. The wave is decided on the ledger; its members are the following
        entries of *steps* that sit inside it, so a selection starting mid-wave
        or skipping a member still groups the rest.
        """
        records = self.workspace.flow.steps()
        positions: dict[tuple[object, object], int] = {}
        for position, record in enumerate(records):
            positions.setdefault((record.get("name"), record.get("tool")), position)
        step = steps[index]
        start = positions.get((step.name, step.tool))
        if start is None:
            return index + 1
        wave_end = analysis_wave_end(records, start)
        end, previous = index + 1, start
        while end < len(steps):
            position = positions.get((steps[end].name, steps[end].tool))
            if position is None or not previous < position < wave_end:
                break
            end, previous = end + 1, position
        return end

    def _checker_parallelism(self, steps: list[WorkspaceStep]) -> int:
        available_mb = read_memory_status().available_mb
        if available_mb <= 0:
            return 1
        estimates = [self._step_memory_estimate_mb(step) for step in steps]
        estimate_mb = max(estimates, default=_CHECKER_DEFAULT_STEP_MB)
        reserve_mb = max(_CHECKER_MIN_RESERVE_MB, available_mb * _CHECKER_MEMORY_RESERVE_FRACTION)
        capacity = int(max(0.0, available_mb - reserve_mb) // estimate_mb)
        return max(1, min(len(steps), capacity, self.max_parallel_steps))

    def _step_memory_estimate_mb(self, workspace_step: WorkspaceStep) -> float:
        flow_step = self.get_step(workspace_step.name, workspace_step.tool) or {}
        observed = float(flow_step.get("peak memory (mb)") or 0)
        return max(_CHECKER_MIN_STEP_MB, observed * _CHECKER_OBSERVED_MEMORY_FACTOR)

    def _apply_checklist_gate(self, workspace_step: WorkspaceStep) -> str | None:
        blocked_by = self._blocked_checklist_prerequisite(workspace_step)
        if blocked_by is None:
            return None
        flow_step = self.get_step(workspace_step.name, workspace_step.tool)
        if flow_step is not None:
            flow_step.pop("checklist", None)
            flow_step["checklist_status"] = {
                "status": "blocked",
                "blocked": True,
                "failed_items": [f"prerequisite:{blocked_by}"],
                "source": "home/flow.json",
            }
            steps = self.workspace.flow.steps()
            prerequisite = next(
                (step for step in steps if step.get("name") == blocked_by),
                {"name": blocked_by},
            )
            downstream = [
                step["name"]
                for step in steps[steps.index(flow_step) :]
                if step.get("state") != StateEnum.Skipped.value
            ]
            flow_step["failure"] = checklist_gate_failure(
                prerequisite,
                blocked_step=workspace_step.name,
                downstream_steps=downstream,
                workspace_dir=self.workspace.directory,
            )
            self.save()
        self.workspace.logger.warning(
            "[FLOW] %s(%s) is blocked by checklist gate from %s",
            workspace_step.name,
            workspace_step.tool,
            blocked_by,
        )
        return blocked_by

    def _blocked_checklist_prerequisite(self, workspace_step: WorkspaceStep) -> str | None:
        steps = self.workspace.flow.data.get("steps", [])
        current_index = next(
            (
                index
                for index, step in enumerate(steps)
                if step.get("name") == workspace_step.name
                and step.get("tool") == workspace_step.tool
            ),
            None,
        )
        if current_index is None:
            return None
        current = steps[current_index]
        if ledger_category(current) == FlowStepCategory.CHECKER:
            return None

        prerequisite_name = explicit_input_step(current)
        if prerequisite_name is not None:
            prerequisites = [
                step
                for step in steps
                if isinstance(step, dict) and step.get("name") == prerequisite_name
            ]
        else:
            prerequisites = []
            # The checks between this step and the step it reads (checkers,
            # and LEC steps, which the input chain also skips) gate it too.
            for step in reversed(steps[:current_index]):
                if not isinstance(step, dict):
                    continue
                prerequisites.append(step)
                if ledger_category(step) != FlowStepCategory.CHECKER and not is_lec_record(step):
                    break

        for prerequisite in prerequisites:
            if prerequisite.get("state") == StateEnum.Skipped.value:
                continue
            if prerequisite.get("checklist_waiver"):
                continue
            checklist = prerequisite.get("checklist_status") or prerequisite.get("checklist")
            if isinstance(checklist, dict) and checklist.get("status") == "blocked":
                return str(prerequisite.get("name") or "previous step")
        return None

    def _run_wave(
        self,
        steps: list[WorkspaceStep],
        *,
        rerun: bool,
        observer=None,
        prepare_step: Callable[[WorkspaceStep], None] | None = None,
    ) -> list[tuple[WorkspaceStep, StateEnum | None]]:
        """Run one analysis wave, or one step, with ``run_wave``'s failure policy.

        Each step is paired with its state, or with None when it never started.
        A wave of several steps runs up to ``_checker_parallelism`` of them at
        once; their begin/end log sections would interleave, so only a step
        run alone has them.
        """
        workers = 1
        from chipcompiler.engine.step import process as step_subprocess

        if len(steps) > 1 and step_subprocess.is_enabled(self.workspace):
            workers = self._checker_parallelism(steps)
            self.workspace.logger.info(
                "[FLOW] analysis wave size=%d workers=%d available_memory_mb=%.1f",
                len(steps),
                workers,
                read_memory_status().available_mb,
            )
        sequential = workers == 1
        wave_observer = None if sequential else WaveObserver(observer, self.workspace.flow)
        step_observer = observer if wave_observer is None else wave_observer

        def run_one(step: WorkspaceStep) -> StateEnum:
            raise_if_cancelled(step_observer)
            if sequential:
                self.workspace.logger.log_section(f"{step.tool} - begin step - {step.name}")
            if prepare_step is not None:
                prepare_step(step)
            state = (
                self.run_step(step, rerun=rerun)
                if step_observer is None
                else self.run_step(step, rerun=rerun, observer=step_observer)
            )
            if sequential:
                self.workspace.logger.log_section(f"{step.tool} - end step - {step.name}")
            return state

        outcomes = run_wave(
            steps,
            run_one,
            workers=workers,
            stops_flow=_stops_flow,
            interrupt=None if wave_observer is None else wave_observer.interrupt,
        )
        return outcomes

    def run_step(
        self,
        workspace_step: WorkspaceStep,
        *,
        rerun: bool = False,
        observer=None,
    ) -> StateEnum:
        """
        run single step

        A parallel analysis wave runs this on several threads over one ledger.
        Every ledger read-modify-write, and every refresh that renders the
        ledger into checklists and reports, holds the ledger lock; so does the
        completion transaction (terminal state, completion callback, rollback).
        Only the tool execution runs outside it. The wave's observer takes the
        same lock for each callback (``WaveObserver``), so there is one lock to
        order and none can invert.
        """
        step_tag = f"{workspace_step.name}({workspace_step.tool})"
        ledger = self.workspace.flow

        with ledger_lock(ledger):
            blocked_by = self._apply_checklist_gate(workspace_step)
            if blocked_by is not None:
                # Reported like a step that failed: the run names it and why.
                notify_step_completed(
                    self, observer, workspace_step, StateEnum.Invalid, blocked_by, None
                )
                return StateEnum.Invalid
            persisted = None if rerun else self.get_step(workspace_step.name, workspace_step.tool)
            persisted_state = persisted.get("state") if persisted is not None else None
            finished_state = (
                StateEnum(str(persisted_state)) if is_finished_step_state(persisted_state) else None
            )
            skip_reason = str((persisted or {}).get("skip_reason") or "").strip()

        if finished_state is not None:
            if finished_state == StateEnum.Skipped:
                suffix = f": {skip_reason}" if skip_reason else ""
                self.workspace.logger.info("[SKIP] %s is marked Skipped%s", step_tag, suffix)
            else:
                self.workspace.logger.info("[SKIP] %s already succeeded", step_tag)
            self.clear_db_engine_after_step(workspace_step, finished_state)
            notify_flow_observer(observer, "on_step_skipped", workspace_step)
            with ledger_lock(ledger):
                _refresh_qor_report(self.workspace, step_tag)
            return finished_state

        with ledger_lock(ledger):
            _reset_unfinished_terminal_state(self, workspace_step, step_tag)

            # set state ongoing
            start_time = time.time()
            timing_constraints = self.timing_constraint_facts()
            flow_step = self.get_step(workspace_step.name, workspace_step.tool)
            execution_marker = getattr(observer, "execution", None)
            operation_marker = getattr(observer, "runtime_operation", None)
            if isinstance(execution_marker, dict) or isinstance(operation_marker, dict):
                if flow_step is None:
                    raise RuntimeError(f"cannot persist runtime operation marker for {step_tag}")
                previous_state = flow_step.get("state")
                validate_transition(
                    previous_state,
                    StateEnum.Ongoing.value,
                    workspace_step.name,
                    workspace_step.tool,
                )
                previous_info = dict(flow_step.get("info", {}))
                info = flow_step.setdefault("info", {})
                previous_resources = flow_step.pop("resource_observation", None)
                if isinstance(execution_marker, dict):
                    info["execution"] = {**execution_marker, "started_at": start_time}
                elif isinstance(operation_marker, dict):
                    info["runtime_operation"] = {
                        **operation_marker,
                        "started_at": start_time,
                    }
                flow_step["state"] = StateEnum.Ongoing.value
                if not self.save():
                    flow_step["state"] = previous_state
                    flow_step["info"] = previous_info
                    if previous_resources is not None:
                        flow_step["resource_observation"] = previous_resources
                    raise RuntimeError(f"failed to persist runtime operation marker for {step_tag}")
            else:
                if flow_step is not None and not self.set_state(
                    name=workspace_step.name,
                    tool=workspace_step.tool,
                    state=StateEnum.Ongoing,
                ):
                    raise RuntimeError(f"failed to persist ongoing state for {step_tag}")
            previous_step = deepcopy(flow_step) if flow_step is not None else None
        notify_flow_observer(observer, "on_step_started", workspace_step)

        from chipcompiler.replay.completion import finalize as finalize_replay
        from chipcompiler.replay.completion import prepare as prepare_replay

        log_since = LogMark.take(workspace_step.log.file)
        from chipcompiler.engine.step.artifact_publication import publish_step_artifacts

        from .step_data_cleanup import PublicationReceipt, cleanup_step_data

        receipt = PublicationReceipt()
        replay_attempt = None
        try:
            replay_attempt = prepare_replay(self.workspace, workspace_step)
            receipt.replay = True
        except Exception:
            logger.warning("Cannot prepare Replay for %s", step_tag, exc_info=True)

        execution = None
        try:
            execution = execute_tool_step(
                self.workspace,
                workspace_step,
                self.engine_db,
                observer=observer,
                started_at=start_time,
                worker_module=self.step_worker_module,
                layout_image=self._should_save_layout_image(),
                replay_attempt=replay_attempt,
            )
            step_error = execution.error
            error_kind = execution.error_kind or FailureKind.TOOL_ERROR
            elapsed = execution.elapsed_seconds
            peak_memory_mb = execution.peak_memory_mb
            runtime = execution.runtime
            resources = getattr(execution, "resource_observation", None)
        except (Exception, SystemExit) as exc:
            execution = None
            step_error = record_tool_failure(self.workspace.logger, step_tag, exc)
            error_kind = FailureKind.ENGINE_ERROR
            elapsed = time.time() - start_time
            peak_memory_mb = 0.0
            runtime = f"{int(elapsed // 3600)}:{int((elapsed % 3600) // 60)}:{int(elapsed % 60)}"
            resources = None

        if execution is not None and step_error is None:
            receipt.display = not getattr(execution, "publication_degraded", False)
            try:
                publish_step_artifacts(workspace_step)
                receipt.artifacts = True
            except Exception:
                logger.warning("Cannot archive step artifacts for %s", step_tag, exc_info=True)

        # What the tool decided on its own, read before taking the ledger lock.
        notices = log_notices(
            workspace_step.log.file,
            log_since,
            step_name=workspace_step.name if step_error is None else None,
            step_dir=getattr(workspace_step, "directory", None),
            workspace_dir=self.workspace.directory,
            started_at=start_time,
            no_clock=self.workspace.parameters.data.get("_flow", {}).get("no_clock") is True,
            is_default=lambda param, value: is_untouched_default(
                self.workspace, param, workspace_step.name, value
            ),
        )
        failure_notices = [n for n in notices if n["code"] == TARGET_DENSITY_IGNORED]
        state = StateEnum.Imcomplete
        terminal_persisted = False
        checklist_current = False
        completed = False
        interrupted_stages: list[dict] = []
        placement_only = self._is_placement_only_step(workspace_step)
        # One ledger transaction persists the terminal state, publishes the
        # completion (the snapshot commit) and rolls the state back when that
        # commit fails: a sibling step of a parallel wave never publishes a
        # snapshot holding a state that is then rolled back.
        from chipcompiler.replay.retention import cleanup_after_completion

        with cleanup_after_completion(workspace_step, replay_attempt), ledger_lock(ledger):
            try:
                try:
                    if resources is not None:
                        current = self.get_step(workspace_step.name, workspace_step.tool)
                        if current is not None:
                            current["resource_observation"] = resources
                    if step_error is None:
                        state = (
                            StateEnum.Success
                            if self.check_step_result(workspace_step=workspace_step)
                            else StateEnum.Imcomplete
                        )
                        if state == StateEnum.Imcomplete:
                            step_error = f"{step_tag} did not produce the required outputs."
                            error_kind = FailureKind.OUTPUTS_MISSING

                    if state == StateEnum.Imcomplete:
                        interrupted_stages += _finalize_interrupted_subflow(
                            workspace_step, runtime, peak_memory_mb
                        )

                    if flow_step is not None and not self.set_state(
                        name=workspace_step.name,
                        tool=workspace_step.tool,
                        state=state,
                        runtime=runtime,
                        peak_memory=peak_memory_mb,
                        clear_runtime_operation=True,
                        failure=self._step_failure(
                            workspace_step, error_kind, step_error, log_since, execution, start_time
                        ),
                        notices=notices if state == StateEnum.Success else failure_notices,
                    ):
                        raise RuntimeError(f"failed to persist terminal state for {step_tag}")
                    terminal_persisted = True

                    # QoR facts persist only after the ledger commits: a refresh
                    # failure degrades to a warning, never a state rollback attempt.
                    if state == StateEnum.Success:
                        receipt.ledger = flow_step is not None
                        receipt.qor = _save_step_qor_facts(
                            self,
                            workspace_step,
                            step_tag,
                            elapsed=elapsed,
                            peak_memory_mb=peak_memory_mb,
                            timing_constraints=timing_constraints,
                            placement_only=placement_only,
                        )

                    # The workspace QoR report renders the per-step analysis
                    # artifacts refreshed above, so it runs after they exist; a
                    # failure degrades to a warning like the facts refresh.
                    if state == StateEnum.Success and not placement_only:
                        receipt.qor = _refresh_qor_report(self.workspace, step_tag) and receipt.qor
                except (Exception, SystemExit) as exc:
                    failure_message = record_tool_failure(self.workspace.logger, step_tag, exc)
                    if step_error is None:
                        step_error, error_kind = failure_message, FailureKind.ENGINE_ERROR
                    state = StateEnum.Imcomplete
                    interrupted_stages += _finalize_interrupted_subflow(
                        workspace_step, runtime, peak_memory_mb
                    )
                    if flow_step is not None and not self.set_state(
                        name=workspace_step.name,
                        tool=workspace_step.tool,
                        state=state,
                        runtime=runtime,
                        peak_memory=peak_memory_mb,
                        clear_runtime_operation=True,
                        failure=self._step_failure(
                            workspace_step, error_kind, step_error, log_since, execution, start_time
                        ),
                        notices=failure_notices,
                    ):
                        raise RuntimeError(
                            f"failed to persist terminal state for {step_tag}"
                        ) from exc
                    terminal_persisted = True
                finally:
                    if terminal_persisted:
                        checklist_current = _refresh_signoff_checklist(
                            self.workspace, workspace_step
                        )
                        projection = _sync_step_checklist(self, workspace_step)
                        receipt.checklist = (
                            checklist_current
                            and projection is not None
                            and projection.get("status", "unknown") != "unknown"
                        )
                        completed = True
            finally:
                replay_ok = finalize_replay(
                    self.workspace,
                    workspace_step,
                    replay_attempt,
                    state.value,
                    checklist_current=checklist_current,
                )
                receipt.replay = receipt.replay and replay_ok
                try:
                    self.clear_db_engine_after_step(workspace_step, state)
                except (Exception, SystemExit):
                    logger.exception("Failed to release DB engine after %s", step_tag)
                notify_subflow_stages(observer, workspace_step, interrupted_stages)
                if completed:
                    receipt.snapshot = notify_step_completed(
                        self,
                        observer,
                        workspace_step,
                        state,
                        step_error,
                        previous_step,
                    )

        cleanup_step_data(self.workspace, workspace_step, state, receipt)
        self.workspace.logger.info(
            "[RESULT] %s state=%s runtime=%s mem=%sMB",
            step_tag,
            state.value,
            runtime,
            peak_memory_mb,
        )
        return state

    def _step_failure(
        self,
        workspace_step: WorkspaceStep,
        kind: FailureKind,
        error: str | None,
        log_since: LogMark | None,
        execution: StepExecutionResult | None,
        started_at: float,
    ) -> StepFailure | None:
        """The ledger's failure record for a step that ended with *error*."""
        if error is None:
            return None
        return step_failure(
            kind,
            error,
            log_file=workspace_step.log.file,
            workspace_dir=self.workspace.directory,
            log_since=log_since,
            step_name=workspace_step.name,
            step_dir=workspace_step.directory,
            started_at=started_at,
            no_clock=self.workspace.parameters.data.get("_flow", {}).get("no_clock") is True,
            resource_observation=execution.resource_observation if execution else None,
            substage=execution.substage if execution else None,
            structured_error=execution.structured_error if execution else None,
        )

    def init_db_engine_for_step(self, workspace_step: WorkspaceStep) -> bool:
        """Initialize the native DB engine from an explicitly selected step."""
        if self.engine_db is None:
            self.engine_db = EngineDB(workspace=self.workspace)
        elif self.engine_db.has_init():
            return True

        if workspace_step.tool in LEC_STEP_TOOLS or workspace_step.tool == ToolName.KLAYOUT:
            # LEC and KLayout GDS steps do not use the native ECC database.
            return True
        if self._uses_openroad_placement_db(workspace_step):
            return True

        return self.engine_db.create_db_engine(step=workspace_step)
