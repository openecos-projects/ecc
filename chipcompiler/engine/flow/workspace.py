#!/usr/bin/env python

import logging
import os
from contextlib import suppress
from pathlib import Path

from chipcompiler.analysis.diagnostics.failure import (
    step_failure,
)
from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.flow.document import FlowStepEntry, load_flow_document
from chipcompiler.data.flow.policy import (
    FlowInputResolver,
)
from chipcompiler.data.step import (
    new_step_directory,
    next_step_index,
    recorded_step_directory,
)
from chipcompiler.data.step.failure_types import FailureKind, StepFailure
from chipcompiler.data.step.notice_types import StepNotice
from chipcompiler.data.step.spef import resolve_spef
from chipcompiler.data.types import (
    LEC_STEP_TOOLS,
    FlowStepCategory,
    SkippableStepEnum,
    StateEnum,
    StepBaseEnum,
    StepEnum,
    ToolName,
    default_flow_step_category,
)
from chipcompiler.data.workspace.layout import EccOutput
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.sdc_inputs import clock_frequency
from chipcompiler.engine.db import EngineDB
from chipcompiler.engine.signoff.collector import SignoffPackageCollector
from chipcompiler.engine.signoff.models import (
    SignoffPackageOptions,
    SignoffPackageResult,
)
from chipcompiler.engine.step.input_bindings import database_arguments
from chipcompiler.storage.ledger.writer import ledger_lock
from chipcompiler.tools.chain import apply_info_spef_override, chain_inputs
from chipcompiler.tools.geometry import SNAPSHOT_STEPS, is_geometry_artifact_ready
from chipcompiler.utility import file_digest

logger = logging.getLogger(__name__)

_GEOMETRY_SNAPSHOT_STEPS = SNAPSHOT_STEPS | {StepEnum.DEFVIEW}


class FlowWorkspace:
    """Build and persist the workspace step chain used by the runner."""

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
        from chipcompiler.storage.ledger.writer import save_ledger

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
        failure: StepFailure | None = None,
        notices: list[StepNotice] | None = None,
    ) -> bool:
        from chipcompiler.storage.ledger.writer import set_flow_state

        return set_flow_state(
            self.workspace.flow,
            name,
            tool,
            state,
            runtime,
            peak_memory,
            clear_runtime_operation=clear_runtime_operation,
            failure=failure,
            notices=notices,
            persist=self.save,
        )

    def clear_states(self) -> bool:
        from chipcompiler.storage.ledger.writer import clear_flow_states

        return clear_flow_states(self.workspace.flow, persist=self.save)

    def is_flow_success(self):
        """
        check all steps success
        """
        from chipcompiler.data.types import StateEnum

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
        return not skip_display_plots_requested(self.workspace)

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
                base_dir=self.workspace.directory if self.workspace is not None else None,
            )
        from chipcompiler.tools.registry import get_tool_manifest

        plugin_manifest = get_tool_manifest(str(workspace_step.tool or ""))
        if plugin_manifest is not None and plugin_manifest.distribution == "plugin":
            has_declared = bool(output.def_ or output.verilog)
            if has_declared:
                return bool(
                    (not output.def_ or os.path.exists(output.def_))
                    and (not output.verilog or os.path.exists(output.verilog))
                )
            if workspace_step.directory:
                from chipcompiler.runtime.protocol.termination import get_active_attempt_id
                from chipcompiler.storage.generation.store import GenerationStore

                step_dir = Path(workspace_step.directory)
                store = GenerationStore(step_dir, str(workspace_step.name or "step"))
                active_att = get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID")
                if active_att:
                    staging_dir = store.staging_root / active_att
                    if staging_dir.is_dir():
                        has_staged_file = any(
                            p.is_file() and not p.is_symlink() and p.stat().st_size > 0
                            for p in staging_dir.rglob("*")
                            if "logs" not in p.relative_to(staging_dir).parts
                        )
                        if has_staged_file:
                            return True
                    # F02 / R6-04: Never let an earlier Head satisfy an empty current staging
                    # attempt!
                    head = store.read_head()
                    return head is not None and head.active_generation_id == active_att
                return store.read_head() is not None
            return False
        match workspace_step.name:
            case StepEnum.SYNTHESIS.value:
                if os.path.exists(output.verilog or ""):
                    success = True
            case StepEnum.HARDEN.value:
                # Harden can publish its deliverables without the optional layout snapshot.
                return ecc_output is not None and all(
                    path and Path(path).is_file() and Path(path).stat().st_size
                    for path in (ecc_output.lef, ecc_output.lib, ecc_output.gds)
                )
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
                    path.is_file() and path.stat().st_size > 0
                    for path in map(resolve_spef, spef_list)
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
            case SkippableStepEnum.CHIP_FINISH.value | SkippableStepEnum.DUMMY_FILL.value:
                gds_path = ecc_output.gds if ecc_output else None
                feature_step = getattr(workspace_step.feature, "step", None)
                success = bool(
                    gds_path
                    and os.path.isfile(gds_path)
                    and os.path.getsize(gds_path) > 0
                    and feature_step
                    and os.path.isfile(feature_step)
                    and os.path.getsize(feature_step) > 0
                )
            case (
                SkippableStepEnum.GDS_DRC.value
                | SkippableStepEnum.DENSITY_CHECK.value
                | SkippableStepEnum.GDS_ANTENNA.value
                | SkippableStepEnum.GDS_LVS.value
            ):
                feature_step = getattr(workspace_step.feature, "step", None)
                success = bool(
                    feature_step
                    and os.path.isfile(feature_step)
                    and os.path.getsize(feature_step) > 0
                )
            case _:
                if os.path.exists(output.def_ or "") and os.path.exists(output.verilog or ""):
                    success = True
        if success and ecc_output and ecc_output.db:
            bundle = Path(ecc_output.db)
            if bundle.suffix == ".edb":
                return bundle.is_file() or self._uses_openroad_placement_db(workspace_step)
        if success and workspace_step.name in _GEOMETRY_SNAPSHOT_STEPS:
            geometry_manifest = ecc_output.geometry_manifest if ecc_output else None
            # Both the worker response and the parent's completion transaction use this gate.
            return geometry_manifest is None or is_geometry_artifact_ready(geometry_manifest)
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
        for index, step in enumerate(records):
            input_source = resolver.input_source(index)
            from chipcompiler.tools import create_step

            inputs = chain_inputs(
                self.workspace, step, input_source, resolver.created_step(StepEnum.SYNTHESIS.value)
            )

            # create workspace step
            eda_step = create_step(
                workspace=self.workspace,
                step=step["name"],
                eda=step["tool"],
                input_def=inputs.def_,
                input_verilog=inputs.verilog,
                **database_arguments(
                    step["tool"],
                    selected=inputs.golden_verilog if step["tool"] in LEC_STEP_TOOLS else inputs.db,
                    physical_db=inputs.db,
                ),
                input_gds=inputs.gds,
                step_directory=Path(self.workspace.directory) / recorded_step_directory(step),
                initialize_config=initialize_config,
                check_dependency=executable_steps is None or step["name"] in executable_steps,
            )
            # save workspace step
            if eda_step is not None:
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
            else:
                self.set_state(
                    name=step["name"],
                    tool=step["tool"],
                    state=StateEnum.Imcomplete,
                    failure=step_failure(
                        FailureKind.ENGINE_ERROR,
                        f"ECC could not create the step workspace for {step['name']}",
                        log_file=None,
                        workspace_dir=self.workspace.directory,
                    ),
                )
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
        # LEC measures the solver child directly, excluding worker setup and layout export.
        if workspace_step.tool not in LEC_STEP_TOOLS or "run" not in payload:
            payload["run"] = {
                "state": state.value,
                "runtime_seconds": round(runtime_seconds, 3),
                "peak_memory_mb": round(peak_memory_mb, 3),
            }
        payload.setdefault("constraints", {})["sdc"] = timing_constraints
        from chipcompiler.tools.ecc.phase_actions import ACTION_STEPS, phase_actions

        if workspace_step.name in ACTION_STEPS:
            payload.pop("actions", None)
            if state == StateEnum.Success:
                payload["actions"] = phase_actions(workspace_step, Path(self.workspace.directory))
        return json_write(file_path=feature_path, data=payload, indent=2)
