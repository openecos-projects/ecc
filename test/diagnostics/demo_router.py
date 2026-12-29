"""Standalone router plugin fixture for Stage C worker tests."""

import json
from pathlib import Path


def write_demo_router_plugin(plugin_root: Path) -> Path:
    """Create a real standalone plugin package directory under *plugin_root/demo_router*."""
    pkg_dir = plugin_root / "demo_router"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    (pkg_dir / "__init__.py").write_text(
        '''"""Demo external router plugin providing real ToolModule + frozen WorkspaceStepBase."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.workspace.layout import LogPaths, WorkspaceStepBase

STEP_CONFIG_READS: dict[str, tuple[str, ...]] = {}


@dataclass(frozen=True)
class DemoRouterStep(WorkspaceStepBase):
    attempt_id: str = "att_demo"
    invocation_id: str = "inv_01"
    upstream_generation_ids: dict[str, str] = field(default_factory=dict)
    argv: tuple[str, ...] = ()


def is_eda_exist() -> bool:
    return True


def build_step(
    *,
    workspace: Any,
    step_name: str,
    input_def: Path | None = None,
    input_verilog: Path | None = None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    step_directory: Path | None = None,
    input_gds: Path | None = None,
    **kwargs: Any,
) -> DemoRouterStep:
    import json

    _ = (
        workspace,
        input_def,
        input_verilog,
        input_db,
        output_def,
        output_verilog,
        output_gds,
        input_gds,
    )
    step_dir = Path(step_directory) if step_directory else Path(".")
    log_dir = step_dir / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg: dict[str, Any] = {}
    cfg_path = step_dir / "demo_router_config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    return DemoRouterStep(
        tool="demo_router",
        name=step_name,
        directory=step_dir,
        log=LogPaths(dir=log_dir, file=log_dir / f"{step_name}.log"),
        attempt_id=str(kwargs.get("attempt_id", cfg.get("attempt_id", "att_demo"))),
        invocation_id=str(kwargs.get("invocation_id", cfg.get("invocation_id", "inv_01"))),
        upstream_generation_ids=dict(
            kwargs.get("upstream_generation_ids", cfg.get("upstream_generation_ids", {}))
        ),
        argv=tuple(kwargs.get("argv", cfg.get("argv", ()))),
    )


def build_step_space(step: WorkspaceStepBase) -> None:
    Path(step.directory).mkdir(parents=True, exist_ok=True)


def build_step_config(workspace: Any, step: WorkspaceStepBase) -> None:
    _ = (workspace, step)


def run_step(workspace: Any, step: WorkspaceStepBase, ecc_module: Any = None) -> bool:
    _ = (workspace, step, ecc_module)
    return True
''',
        encoding="utf-8",
    )

    # 1. Local plugin diagnostic-rules.v1.json (mapped to canonical code in frozen
    # eda-errors.v1.json)
    rules_path = pkg_dir / "diagnostic-rules.v1.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tool_id": "demo_router",
                "rules": {
                    "demo_router.via_stack_blocked": {
                        "canonical_code": "routing.congestion_infeasible",
                        "rule_maturity": "reviewed",
                        "contains": "VIA_STACK_BLOCKED",
                        "summary": "Demo router via stack blocked on M3-M4",
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Frozen-schema-compliant tool.toml
    (pkg_dir / "tool.toml").write_text(
        "\n".join(
            [
                "schema_version = 1",
                'tool_id = "demo_router"',
                'distribution = "plugin"',
                'ownership = "third_party"',
                "adapter_api = 1",
                'entry = "chipcompiler.tools.demo_router.adapter:DemoRouterAdapter"',
                "deferred = false",
                "skip_dependency_check = true",
                'db_lifetime = "per_step"',
                'local_rules_path = "diagnostic-rules.v1.json"',
                "",
                "[[provides]]",
                'capability = "routing.via_polish"',
                "major = 1",
                'transport = "exec"',
                'result_protocol = "adapter_log"',
                'extractor = "chipcompiler.tools.demo_router.extractor:DemoRouterExtractor"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    # 3. Real Extractor emitting schema-compliant Findings with layout_marker + safe action
    (pkg_dir / "extractor.py").write_text(
        """import json
from pathlib import Path
from typing import Any

from chipcompiler.tools.protocol import ExtractionContext, Finding


class DemoRouterExtractor:
    def __init__(self) -> None:
        rules_file = Path(__file__).resolve().parent / "diagnostic-rules.v1.json"
        self._rules = json.loads(rules_file.read_text(encoding="utf-8"))["rules"]

    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        log_text = ""
        if hasattr(source, "stderr_log_path") and source.stderr_log_path.is_file():
            log_text += source.stderr_log_path.read_text(encoding="utf-8", errors="replace")
        if hasattr(source, "stdout_log_path") and source.stdout_log_path.is_file():
            log_text += "\\n" + source.stdout_log_path.read_text(encoding="utf-8", errors="replace")
        rule = self._rules["demo_router.via_stack_blocked"]
        if rule["contains"] not in log_text:
            return ()
        return (
            Finding(
                rule_id="demo_router.via_stack_blocked",
                rule_version=1,
                summary=rule["summary"],
                canonical_code=rule["canonical_code"],
                substage="via_polish",
                severity="error",
                facts={
                    "via_stack": "M3_M4",
                    "secret_token": "ecc_pat_0123456789abcdef0123456789abcdef",
                    "source_path": "/nfs/private/tenant/rtl/top.v",
                },
                evidence=(
                    {
                        "type": "layout_marker",
                        "artifact_ref": f"step://{context.step_id}/{context.attempt_id}/markers.json",
                        "generation_id": context.attempt_id,
                        "coordinate_space": "design_dbu",
                        "dbu_per_micron": 1000,
                        "bbox": [120500, 240000, 128000, 248500],
                        "layer": "M3",
                        "rule": "VIA.M3_M4.BLOCKED",
                    },
                ),
                actions=(
                    {
                        "id": "open_step_log",
                        "tier": "guided",
                        "label_key": "action.open_step_log",
                        "label_fallback": "Inspect demo_router step log",
                        "ui_target": "open_log",
                    },
                ),
            ),
        )
""",
        encoding="utf-8",
    )

    # 4. Real ToolAdapter loaded by production load_tool_adapter() and executed via
    # ProcessManagedToolRunner
    (pkg_dir / "adapter.py").write_text(
        """import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.engine.step.managed import InvocationSpec
from chipcompiler.tools.demo_router.extractor import DemoRouterExtractor
from chipcompiler.tools.protocol import (
    ExtractionContext,
    ManagedToolRunner,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    StepReport,
    ToolManifest,
    safe_run_extractor,
)


class DemoRouterAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = DemoRouterExtractor()
        rules_file = Path(__file__).resolve().parent / "diagnostic-rules.v1.json"
        self._local_rules = json.loads(rules_file.read_text(encoding="utf-8"))["rules"]

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        return ProbeReport(True, self.manifest.tool_id, tool_version="1.0.0")

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "demo_via_polish"))
        argv = tuple(str(x) for x in request.get("argv", ()))
        spec = InvocationSpec(
            argv=argv,
            cwd=staging_dir,
            step_id=step_id,
            step_kind="routing",
            capability="routing.via_polish@1",
            tool_id=self.manifest.tool_id,
            tool_version="1.0.0",
            attempt_id=attempt_id,
            invocation_id=str(request.get("invocation_id", "inv_01")),
            quarantine_dir=(
                Path(str(request["quarantine_dir"])) if request.get("quarantine_dir") else None
            ),
            upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
        )
        return PreparedStep(
            step_id=step_id,
            step_kind="routing",
            capability="routing.via_polish@1",
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=(spec,),
            metadata={"attempt_id": attempt_id},
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        attempt_id = str(step.metadata.get("attempt_id", "att_demo"))
        invocations = []
        diagnostics = []
        status = "ok"
        for spec in step.invocation_specs:
            report = runner.invoke(spec)
            invocations.append(report)
            ctx = ExtractionContext(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                tool_version=spec.tool_version,
                adapter="demo_router",
                local_rules=self._local_rules,
            )
            diagnostics.extend(
                safe_run_extractor(
                    self._extractor,
                    report,
                    ctx,
                    termination_refs=(report.termination_record["termination_id"],),
                )
            )
            if report.signal_number is not None:
                status = "crashed"
                break
            if report.timed_out:
                status = "timed_out"
                break
            if report.raw_returncode != 0:
                status = "failed"
                break
        return StepReport(
            step_id=step.step_id,
            attempt_id=attempt_id,
            tool_id=self.manifest.tool_id,
            status=status,  # type: ignore[arg-type]
            invocations=tuple(invocations),
            diagnostics=tuple(diagnostics),
        )
""",
        encoding="utf-8",
    )

    return pkg_dir
