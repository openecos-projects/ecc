"""True End-to-End Stage C Reverse Extensibility Test (v3.0 §6 / SPI-01..SPI-18).

Proves that a brand-new standalone EDA router plugin package (`demo_router`) with:
  - real `tool.toml` validated against frozen `tool-manifest.v1.schema.json`
  - real `build_tool_index()` compilation into a temporary `tool-index.v1.json`
  - real `adapter.py` + `extractor.py` + local `diagnostic-rules.v1.json`
  - dynamic loading through production `load_tool_adapter()`
  - real child process execution through production `ProcessManagedToolRunner` (both failure AND
    success paths)
  - authoritative ADR-D2 `GenerationStore.commit_generation()` on success
  - authoritative ADR-D5 `resolve_attempt_outcome()` + ADR-D6 `rank_diagnostics()`
  - strict `Draft202012Validator` validation of emitted `DiagnosticRecord v2` (including
    `layout_marker` + safe `open_step_log` action)
  - real 4D ExportSafe privacy projection in BOTH Python & TypeScript
  - real `@ecos/error-core` decode/rank/project AND real `@ecos/error-ui` Vue `<DiagnosticCard>` +
    `<EvidenceList>` DOM rendering in BOTH `web_user` and `studio_user` audiences
  - real `ecc-benchmark-suite` dynamic plan evaluation across BOTH enabled-step success AND
    enabled-step failure paths + exit 24 zero-retry
  - automated proof of ZERO core-repository file modifications during plugin execution!
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.catalog import (
    FlowStepDescriptor,
    build_default_flow_catalog,
    resolve_flow_plan,
)
from chipcompiler.data.handshake import (
    ResponseStatus,
    clear_response,
    load_response,
    write_request,
)
from chipcompiler.diagnostics.privacy import project_diagnostic_for_audience
from chipcompiler.diagnostics.ranking import rank_diagnostics
from chipcompiler.engine.step.arbitration import resolve_attempt_outcome
from chipcompiler.engine.step.process import PAYLOAD_SCHEMA_VERSION, _attach_d5_arbitration
from chipcompiler.tools.build_tool_index import build_tool_index
from chipcompiler.tools.protocol import ToolManifest
from chipcompiler.tools.registry import list_tool_manifests

ECC_ROOT = Path(__file__).resolve().parents[2]
REPOS_ROOT = Path(__file__).resolve().parents[4]
TOOL_MANIFEST_SCHEMA_PATH = ECC_ROOT / "contracts" / "tool-manifest.v1.schema.json"
DIAGNOSTIC_V2_SCHEMA_PATH = ECC_ROOT / "contracts" / "diagnostic.v2.schema.json"
EDA_ERRORS_SLICE_PATH = ECC_ROOT / "contracts" / "eda-errors.v1.json"


def _write_demo_router_plugin(plugin_root: Path) -> Path:
    """Create a real standalone plugin package directory under *plugin_root/demo_router*."""
    pkg_dir = plugin_root / "demo_router"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    (pkg_dir / "__init__.py").write_text(
        '''"""Demo external router plugin providing real ToolModule + frozen WorkspaceStepBase."""
from __future__ import annotations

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
        """from __future__ import annotations

import json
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
        """from __future__ import annotations

import json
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


def _validate_draft202012(schema_path: Path, instance: Any) -> list[str]:
    """Validate *instance* against *schema_path* using real Draft202012Validator (in-process or via
    ecos-agent venv).
    """
    try:
        from jsonschema import Draft202012Validator

        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        return [
            f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}"
            for e in Draft202012Validator(schema).iter_errors(instance)
        ]
    except ImportError:
        site_pkgs = REPOS_ROOT / "ecos-agent" / ".venv" / "lib" / "python3.13" / "site-packages"
        py_candidates = [
            REPOS_ROOT / "ecos-agent" / ".venv" / "bin" / "python3",
            Path.home() / ".local/share/uv/python/cpython-3.13.13-linux-x86_64-gnu/bin/python3",
            Path(shutil.which("python3.13") or ""),
        ]
        py313 = next((p for p in py_candidates if p and p.is_file()), None)
        assert py313 is not None and site_pkgs.is_dir(), (
            "Neither in-process jsonschema nor Python 3.13 + ecos-agent jsonschema "
            "available for Draft202012Validator"
        )
        code = (
            "import json, sys; from pathlib import Path; "
            "from jsonschema import Draft202012Validator; "
            "schema = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8')); "
            "inst = json.loads(sys.stdin.read()); "
            "errs = [f\"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}\" "
            "for e in Draft202012Validator(schema).iter_errors(inst)]; "
            "print(json.dumps(errs))"
        )
        proc = subprocess.run(
            [str(py313), "-c", code, str(schema_path)],
            input=json.dumps(instance),
            env={**os.environ, "PYTHONPATH": str(site_pkgs)},
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)


def _git_status_porcelain(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def test_stage_c_reverse_extensibility_end_to_end(tmp_path: Path) -> None:
    # Snapshot git status of core + consumer repos BEFORE plugin test to prove ZERO core mutations!
    monitored_repos = [
        ECC_ROOT,
        REPOS_ROOT / "ecc_web",
        REPOS_ROOT / "ecos-studio",
        REPOS_ROOT / "ecc-benchmark-suite",
    ]
    before_status = {
        repo: _git_status_porcelain(repo) for repo in monitored_repos if (repo / ".git").exists()
    }

    # 1. Materialize real standalone plugin directory + validate tool.toml against frozen
    # tool-manifest.v1.schema.json
    plugin_root = tmp_path / "plugins"
    pkg_dir = _write_demo_router_plugin(plugin_root)
    raw_manifest = tomllib.loads((pkg_dir / "tool.toml").read_text(encoding="utf-8"))
    manifest_errors = _validate_draft202012(TOOL_MANIFEST_SCHEMA_PATH, raw_manifest)
    assert manifest_errors == [], f"Plugin tool.toml violated frozen schema: {manifest_errors}"

    # 2. Compile real tool-index.v1.json including the 6 built-in manifests + new demo_router plugin
    compiled_tools_dir = tmp_path / "compiled_tools"
    compiled_tools_dir.mkdir()
    builtin_tools_dir = ECC_ROOT / "chipcompiler" / "tools"
    for builtin_toml in sorted(builtin_tools_dir.glob("*/tool.toml")):
        dst = compiled_tools_dir / builtin_toml.parent.name
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(builtin_toml, dst / "tool.toml")
    shutil.copytree(pkg_dir, compiled_tools_dir / "demo_router")

    compiled_index = build_tool_index(compiled_tools_dir)
    assert len(compiled_index["tools"]) == 7
    assert "demo_router" in compiled_index["manifest_digests"]
    demo_entry = next(t for t in compiled_index["tools"] if t["tool_id"] == "demo_router")
    plugin_manifest = ToolManifest.from_dict(demo_entry)
    assert any(
        m.tool_id == "demo_router" for m in list_tool_manifests(extra_manifests=(plugin_manifest,))
    )

    # 3. Declare optional step purely through FlowCatalog extension & verify provider binding
    catalog = build_default_flow_catalog(
        extensions=(
            FlowStepDescriptor(
                step_id="demo_via_polish",
                step_kind="routing",
                capability="routing.via_polish@1",
                tool_id="demo_router",
                optional=True,
                depends_on=("routing",),
            ),
        )
    )
    plan_default = resolve_flow_plan(
        catalog, validate_providers=True, extra_manifests=(plugin_manifest,)
    )
    assert "demo_via_polish" in plan_default.optional_steps
    plan_enabled = resolve_flow_plan(
        catalog,
        enable_optional={"demo_via_polish"},
        validate_providers=True,
        extra_manifests=(plugin_manifest,),
    )
    assert "demo_via_polish" in plan_enabled.required_steps
    assert plan_enabled.step_providers["demo_via_polish"] == "demo_router"

    # 4. Dispatch brand-new plugin through the REAL production Worker entrypoint
    #    `python -m chipcompiler.engine.step.process` via `write_request()` + stdin v2 payload
    #    with ONLY `ECOS_TOOL_PLUGIN_MANIFESTS` set (ZERO monkeypatching or synthetic scripts!).
    ws_dir = tmp_path / "ws"
    from chipcompiler.data.parameter import Parameters, save_parameter

    (ws_dir / "origin").mkdir(parents=True, exist_ok=True)
    (ws_dir / "home").mkdir(parents=True, exist_ok=True)
    (ws_dir / "origin" / "gcd.v").write_text("module gcd; endmodule\n", encoding="utf-8")
    save_parameter(
        Parameters(
            path=ws_dir / "home" / "params.toml",
            data={"design": "gcd", "top_module": "gcd", "pdk": "ics55"},
        )
    )
    (ws_dir / "home" / "db.json").write_text(json.dumps({"INPUT": {}}), encoding="utf-8")
    flow_records = [
        {
            "name": "demo_via_polish",
            "tool": "demo_router",
            "category": "pnr",
            "directory": "12_demo_via_polish",
            "state": "Unstart",
        }
    ]
    (ws_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": flow_records,
            }
        ),
        encoding="utf-8",
    )
    step_dir = ws_dir / "12_demo_via_polish"
    step_dir.mkdir(parents=True, exist_ok=True)

    fail_cfg = {
        "attempt_id": "att_demo_fail",
        "invocation_id": "inv_01",
        "upstream_generation_ids": {"routing": "att_route_1"},
        "argv": [
            sys.executable,
            "-c",
            "import json, pathlib, sys; "
            "pathlib.Path('markers.json').write_text("
            "json.dumps({'layer': 'M3', 'rule': 'VIA.M3_M4.BLOCKED'})); "
            "sys.stderr.write('ERROR: VIA_STACK_BLOCKED at (120.5, 240.0)\\n'); sys.exit(1)",
        ],
    }
    ok_cfg = {
        "attempt_id": "att_demo_ok",
        "invocation_id": "inv_01",
        "upstream_generation_ids": {"routing": "att_route_1"},
        "argv": [
            sys.executable,
            "-c",
            "import pathlib; "
            "pathlib.Path('polished.def').write_text('VERSION 5.8 ; END DESIGN\\n')",
        ],
    }

    fresh_env = {**os.environ, "ECOS_TOOL_PLUGIN_MANIFESTS": str(pkg_dir / "tool.toml")}

    def _run_real_worker(
        cfg: dict[str, Any],
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], Any]:
        import chipcompiler.data as data_api
        from chipcompiler.data.handshake.request import build_step_request, upstream_responses
        from chipcompiler.tools import create_step

        (step_dir / "demo_router_config.json").write_text(json.dumps(cfg), encoding="utf-8")
        prev_env = os.environ.get("ECOS_TOOL_PLUGIN_MANIFESTS")
        os.environ["ECOS_TOOL_PLUGIN_MANIFESTS"] = str(pkg_dir / "tool.toml")
        try:
            ws_obj = data_api.load_workspace(directory=ws_dir, read_only=True)
            assert ws_obj is not None
            demo_step = create_step(
                workspace=ws_obj,
                step="demo_via_polish",
                eda="demo_router",
                input_def=None,
                input_verilog=None,
                step_directory=step_dir,
                initialize_config=False,
            )
            assert demo_step is not None
            # R6-08 / R6-18: Exercise REAL production parent request builder & upstream_responses!
            assert upstream_responses(ws_dir, flow_records, 0) == {}
            req = build_step_request(
                ws_dir,
                flow_records,
                demo_step,
                attempt_id=cfg["attempt_id"],
                layout_image=False,
            )
        finally:
            if prev_env is None:
                os.environ.pop("ECOS_TOOL_PLUGIN_MANIFESTS", None)
            else:
                os.environ["ECOS_TOOL_PLUGIN_MANIFESTS"] = prev_env
        clear_response(step_dir)
        write_request(req)
        res_path = step_dir / "log" / f"worker_result_{cfg['attempt_id']}.json"
        res_path.parent.mkdir(parents=True, exist_ok=True)
        res_path.unlink(missing_ok=True)
        worker_payload = {
            "schema_version": PAYLOAD_SCHEMA_VERSION,
            "step_directory": str(step_dir),
            "attempt_id": cfg["attempt_id"],
            "result_path": str(res_path),
            "parent_pid": os.getpid(),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "chipcompiler.engine.step.process"],
            input=json.dumps(worker_payload),
            cwd=str(ECC_ROOT),
            env=fresh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_path.is_file(), (
            f"Real worker did not emit result.json (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        res_json = json.loads(res_path.read_text(encoding="utf-8"))
        # Temporarily set ECOS_TOOL_PLUGIN_MANIFESTS in parent process to validate rsp.json via
        # load_response
        prev_env = os.environ.get("ECOS_TOOL_PLUGIN_MANIFESTS")
        os.environ["ECOS_TOOL_PLUGIN_MANIFESTS"] = str(pkg_dir / "tool.toml")
        try:
            rsp = load_response(step_dir)
        finally:
            if prev_env is None:
                os.environ.pop("ECOS_TOOL_PLUGIN_MANIFESTS", None)
            else:
                os.environ["ECOS_TOOL_PLUGIN_MANIFESTS"] = prev_env
        return proc, res_json, rsp

    # 4a. Real Worker FAILURE path (rc=1 -> ok=False, committed=False, rsp.json=failed)
    fail_proc, fail_result, fail_rsp = _run_real_worker(fail_cfg)
    assert fail_proc.returncode == 1, (
        f"Expected worker exit 1, got {fail_proc.returncode}:\n{fail_proc.stderr}"
    )
    assert fail_result.get("ok") is False, fail_result
    assert fail_result.get("committed") is False, fail_result
    assert fail_rsp is not None and fail_rsp.status is ResponseStatus.FAILED, fail_rsp
    assert fail_rsp.attempt_id == "att_demo_fail"
    assert (step_dir / ".staging" / "att_demo_fail" / "markers.json").is_file()
    assert len(fail_result.get("diagnostics") or []) == 1, fail_result
    assert len(fail_result.get("child_terminations") or []) == 1, fail_result
    term_files = list((step_dir / ".staging" / "att_demo_fail").rglob("term_*.json"))
    assert len(term_files) == 1, list((step_dir / ".staging" / "att_demo_fail").rglob("*"))
    term_record = json.loads(term_files[0].read_text(encoding="utf-8"))
    diag = fail_result["diagnostics"][0]

    # 4b. Real Worker SUCCESS path (rc=0 -> ok=True, committed=True, rsp.json=success, immutable
    # Generation)
    ok_proc, ok_result, ok_rsp = _run_real_worker(ok_cfg)
    assert ok_proc.returncode == 0, (
        f"Expected worker exit 0, got {ok_proc.returncode}:\n"
        f"STDOUT:\n{ok_proc.stdout}\nSTDERR:\n{ok_proc.stderr}"
    )
    assert ok_result.get("ok") is True, ok_result
    assert ok_result.get("committed") is True, ok_result
    assert ok_result.get("active_generation_id") == "att_demo_ok", ok_result
    assert ok_rsp is not None and ok_rsp.status is ResponseStatus.SUCCESS, ok_rsp
    assert ok_rsp.attempt_id == "att_demo_ok"
    assert (step_dir / ".generations" / "att_demo_ok" / "polished.def").is_file()
    # F02: Verify centralized Worker commit preserved upstream_generation_ids provenance & resume
    # eligibility!
    from chipcompiler.engine.storage.generations import GenerationStore, evaluate_resume_eligibility

    ok_store = GenerationStore(step_dir, "demo_via_polish")
    resume_ok = evaluate_resume_eligibility(
        ok_store,
        expected_upstream_generations={"routing": "att_route_1"},
        required_relative_paths=("polished.def",),
    )
    assert resume_ok.eligible is True, resume_ok

    worker_out = {
        "fail_status": "failed" if not fail_result.get("ok") else "ok",
        "fail_returncode": int(fail_result["child_terminations"][0]["raw_returncode"]),
        "fail_step_id": "demo_via_polish",
        "ok_status": "ok" if ok_result.get("ok") and ok_result.get("committed") else "failed",
        "ok_returncode": int(ok_result["child_terminations"][0]["raw_returncode"]),
        "ok_generation_id": ok_result.get("active_generation_id"),
    }

    # Verify production `_attach_d5_arbitration` fed directly by REAL Worker
    # `fail_result["child_terminations"]`
    d5_attached = _attach_d5_arbitration(
        {},
        attempt_id="att_demo_fail",
        returncode=fail_proc.returncode,
        step_committed=bool(fail_result.get("committed")),
        child_terminations=fail_result["child_terminations"],
    )
    assert d5_attached["arbitration"]["job_status"] == "failed", d5_attached
    assert d5_attached["arbitration"]["primary_code"] == "routing.congestion_infeasible", (
        d5_attached
    )

    # 5. Strictly validate emitted DiagnosticRecord v2 against frozen diagnostic.v2.schema.json +
    # registered canonical code!
    diag_errors = _validate_draft202012(DIAGNOSTIC_V2_SCHEMA_PATH, diag)
    assert diag_errors == [], (
        f"Stage C DiagnosticRecord violated diagnostic.v2.schema.json: {diag_errors}"
    )

    eda_codes = set(json.loads(EDA_ERRORS_SLICE_PATH.read_text(encoding="utf-8"))["codes"].keys())
    assert diag["code"] in eda_codes, (
        f"Emitted code {diag['code']!r} must be registered in eda-errors.v1.json"
    )
    assert diag["producer"]["rule_id"] == "demo_router.via_stack_blocked"
    assert diag["evidence"][0]["type"] == "layout_marker"
    assert diag["actions"][0]["id"] == "open_step_log"

    # 6. Authoritative D5 arbitration driven by REAL TerminationRecord fields (NOT fabricated
    # constants!) + D6 ranking
    obs = term_record["observed_exit"]
    oom_delta = sum(
        int(ev.get("oom_kill_delta", 0)) for ev in (term_record.get("resource_events") or [])
    )
    arb = resolve_attempt_outcome(
        execution_facts={
            "attempt_id": term_record["attempt_id"],
            "alive": False,
            "exit_kind": obs["kind"],
            "raw_returncode": obs["raw_returncode"],
            "signal_number": obs["signal_number"],
            "step_bound": True,
            "domain_failure_code": diag["code"],
            "domain_failure_confidence": diag["confidence"],
        },
        stop_decisions=list(term_record.get("stop_events") or []),
        committed_results={"all_required_committed": False, "current_step_committed": False},
        resource_evidence={
            "oom_kill_delta": oom_delta,
            "docker_oom_killed": False,
            "process_tree_isolated": True,
            "resource_domain_exclusive": True,
            "victim_identity_verified": False,
            "evidence_complete": bool(term_record["evidence_complete"]),
        },
    )
    assert arb.job_status == "failed"
    assert arb.primary_code == "routing.congestion_infeasible"
    ranked = rank_diagnostics([diag])
    assert ranked.primary is not None and ranked.primary["code"] == diag["code"]

    # 7. ExportSafe 4D privacy projection strips ecc_pat_ & host paths identically in Python &
    # TypeScript!
    export_safe = project_diagnostic_for_audience(diag, "support_export")
    serialized = json.dumps(export_safe)
    assert "/nfs/private/tenant" not in serialized
    assert "ecc_pat_" not in serialized
    assert export_safe["code"] == diag["code"]

    # 8. TypeScript `@ecos/error-core` + real Vue `@ecos/error-ui` rendering for BOTH Web and
    # Studio!
    ts_check = (
        "import { decodeDiagnosticInput, rankDiagnostics, projectDiagnosticForAudience } "
        "from './packages/error-core/dist/index.js';"
        "const raw = JSON.parse(process.argv[1]);"
        "const decoded = decodeDiagnosticInput(raw);"
        "if (decoded.status !== 'native' || !decoded.record) "
        "{ console.error(decoded); process.exit(2); }"
        "const ranked = rankDiagnostics([decoded.record]);"
        "const primary = ranked.primary;"
        "const safe = projectDiagnosticForAudience(primary, 'support_export');"
        "console.log(JSON.stringify("
        "{ code: primary.code, evidenceType: primary.evidence[0]?.type, safe }));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", ts_check, json.dumps(diag)],
        cwd=str(REPOS_ROOT / "ecc_web"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"TS @ecos/error-core failed: {proc.stderr}\n{proc.stdout}"
    ts_out: dict[str, Any] = json.loads(proc.stdout)
    assert ts_out["code"] == diag["code"]
    assert ts_out["evidenceType"] == "layout_marker"
    assert "ecc_pat_" not in json.dumps(ts_out["safe"])
    assert "/nfs/private/tenant" not in json.dumps(ts_out["safe"])

    # True Chained Stage C App Consumers (GPT §9.3):
    # 8a. Web HTTP `translateApiError` writes REAL HTTP JSON response -> assert
    # diagnostic/evidence/actions preserved!
    http_out_path = tmp_path / "stage_c_http_response.json"
    http_env = {
        **os.environ,
        "ECOS_STAGE_C_DIAGNOSTIC_JSON": json.dumps(diag),
        "ECOS_STAGE_C_HTTP_OUT_PATH": str(http_out_path),
    }
    http_proc = subprocess.run(
        ["./node_modules/.bin/vitest", "run", "apps/api/src/errors.test.ts"],
        cwd=str(REPOS_ROOT / "ecc_web"),
        env=http_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert http_proc.returncode == 0, (
        f"Web HTTP Stage C failed:\n{http_proc.stdout}\n{http_proc.stderr}"
    )
    assert http_out_path.is_file(), "Web HTTP Stage C did not emit response JSON!"
    http_body = json.loads(http_out_path.read_text(encoding="utf-8"))
    envelope_schema_path = (
        REPOS_ROOT / "ecos-installer" / "contracts" / "core" / "error-envelope.v1.schema.json"
    )
    env_errors = _validate_draft202012(envelope_schema_path, http_body["ecos_error"])
    assert env_errors == [], (
        f"Web HTTP ecos_error violated error-envelope.v1.schema.json: {env_errors}"
    )
    assert http_body["ecos_error"]["diagnostic"]["code"] == diag["code"]
    assert http_body["diagnostic"]["code"] == diag["code"]
    assert len(http_body["diagnostic"]["evidence"]) > 0
    assert len(http_body["diagnostic"]["actions"]) > 0
    assert "ecc_pat_" not in json.dumps(http_body)

    # 8b. Chain THAT EXACT REAL HTTP RESPONSE JSON directly into Vue <DiagnosticCard> +
    # <EvidenceList>!
    vue_env = {**os.environ, "ECOS_STAGE_C_HTTP_BODY_PATH": str(http_out_path)}
    vue_proc = subprocess.run(
        ["./node_modules/.bin/vitest", "run", "packages/error-ui/src/errorUi.test.ts"],
        cwd=str(REPOS_ROOT / "ecc_web"),
        env=vue_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert vue_proc.returncode == 0, (
        f"Chained HTTP -> Vue @ecos/error-ui Stage C failed:\n{vue_proc.stdout}\n{vue_proc.stderr}"
    )

    # 8c. Studio Desktop REAL Electron IPC `serializeIpcError` path chained from THAT SAME HTTP
    # response!
    studio_env = {**os.environ, "ECOS_STAGE_C_HTTP_BODY_PATH": str(http_out_path)}
    studio_proc = subprocess.run(
        ["../../node_modules/.bin/vitest", "run", "electron/services/stageBDesktop.test.ts"],
        cwd=str(REPOS_ROOT / "ecos-studio" / "ecos" / "gui" / "apps" / "desktop-electron"),
        env=studio_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert studio_proc.returncode == 0, (
        f"Studio Desktop Stage C consumer failed:\n{studio_proc.stdout}\n{studio_proc.stderr}"
    )

    # 8d. Real ecos-agent playbook routing consumer chained directly from THAT SAME HTTP response
    # diagnostic!
    agent_src = REPOS_ROOT / "ecos-agent" / "src"
    assert agent_src.is_dir()
    sys.path.insert(0, str(agent_src))
    try:
        from ecos_agent.adapters.ecc_backend.diagnostics import (  # type: ignore[import-not-found]
            failure_record as agent_failure_record,
        )

        agent_rec = agent_failure_record({"failure": http_body["diagnostic"]})
        assert agent_rec["code"] == "routing.congestion_infeasible"
        assert agent_rec["routing"]["playbook"] == "placement_and_congestion"
    finally:
        sys.path.remove(str(agent_src))

    # 9. `ecc-benchmark-suite` evaluates dynamic enabled-step plan driven directly by REAL
    # fresh-worker outputs!
    bench_root = REPOS_ROOT / "ecc-benchmark-suite"
    assert bench_root.is_dir(), "ecc-benchmark-suite required for Stage C E2E verification"
    sys.path.insert(0, str(bench_root))
    try:
        from framework.quality import outcome, retry_for  # type: ignore

        base_q = {
            "setup_wns_ns": 0.1,
            "hold_wns_ns": 0.05,
            "setup_tns_ns": 0.0,
            "hold_tns_ns": 0.0,
            "setup_nvp": 0,
            "hold_nvp": 0,
            "drc_count": 0,
            "lvs_count": 0,
        }
        # 9a. Enabled plugin step succeeds (driven by real ok_report exit code & status!) ->
        # harden_success
        ok_step_state = "Success" if worker_out["ok_status"] == "ok" else "Imcomplete"
        steps_ok = [
            {"name": s, "state": ok_step_state if s == worker_out["fail_step_id"] else "Success"}
            for s in plan_enabled.required_steps
        ]
        assert (
            outcome(
                attempt={
                    "exit_code": int(worker_out["ok_returncode"]),
                    "oom": False,
                    "resource_stop": None,
                    "step_failures": [],
                    "errors": [],
                    "required_steps": list(plan_enabled.required_steps),
                    "systemd_result": "success"
                    if worker_out["ok_returncode"] == 0
                    else "exit-code",
                },
                quality=base_q,
                blockers=set(),
                steps=steps_ok,
                checklist="passed",
                artifacts={"out.gds": 100, "out.lef": 100, "out.lib": 100},
                cts={"cts.rpt": 10},
            )
            == "harden_success"
        )

        # 9b. Enabled plugin step fails (driven by real fail_report exit code, step_id & diagnostic
        # summary!) -> flow_failed!
        fail_step_state = "Imcomplete" if worker_out["fail_status"] != "ok" else "Success"
        steps_fail = [
            {"name": s, "state": fail_step_state if s == worker_out["fail_step_id"] else "Success"}
            for s in plan_enabled.required_steps
        ]
        fail_outcome = outcome(
            attempt={
                "exit_code": int(worker_out["fail_returncode"]),
                "oom": False,
                "resource_stop": None,
                "step_failures": [worker_out["fail_step_id"]],
                "errors": [http_body["diagnostic"]["summary"]],
                "required_steps": list(plan_enabled.required_steps),
                "systemd_result": "exit-code",
            },
            quality=base_q,
            blockers=set(),
            steps=steps_fail,
            checklist="failed",
            artifacts={"out.gds": 100, "out.lef": 100, "out.lib": 100},
            cts={"cts.rpt": 10},
        )
        assert fail_outcome == "flow_failed"

        # 9c. Exit 24 (native crash) triggers ZERO blind retries
        assert (
            retry_for(
                {"oom_retries": 1, "oom_increment_gib": 8, "util_ladder": [0.5, 0.4]},
                {
                    "memory_max_gib": 16,
                    "memory_high_gib": 14,
                    "core_util": 0.5,
                    "oom": False,
                    "resource_stop": None,
                    "errors": [],
                    "exit_code": 24,
                    "step_failures": ["demo_via_polish"],
                    "outcome": "flow_failed",
                    "quality": {},
                    "blocking_items": [],
                },
                [],
            )
            is None
        )
    finally:
        sys.path.remove(str(bench_root))

    # 10. Automated Zero-Core-Edits & Zero-Plugin-Reference proof:
    # (a) git status across ALL core & consumer repos is strictly unchanged, AND
    # (b) ZERO production source files anywhere in core/consumer repos reference `demo_router`!
    after_status = {repo: _git_status_porcelain(repo) for repo in before_status}
    assert after_status == before_status, (
        f"Stage C plugin execution unexpectedly mutated core repos: "
        f"before={before_status} after={after_status}"
    )
    for src_root in (
        ECC_ROOT / "chipcompiler",
        REPOS_ROOT / "ecc_web" / "apps",
        REPOS_ROOT / "ecc_web" / "packages",
        REPOS_ROOT / "ecos-studio" / "ecos" / "gui" / "apps",
        REPOS_ROOT / "ecos-agent" / "src",
        REPOS_ROOT / "ecc-benchmark-suite" / "framework",
    ):
        grep_proc = subprocess.run(
            [
                "git",
                "grep",
                "-l",
                "demo_router",
                "--",
                str(src_root),
                ":(exclude)*.test.ts",
                ":(exclude)*_test.py",
            ],
            cwd=str(src_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert grep_proc.returncode in (0, 1), (
            f"git grep failed with rc={grep_proc.returncode} in {src_root}: {grep_proc.stderr}"
        )
        assert grep_proc.stdout.strip() == "", (
            f"Core/consumer source {src_root} must NOT hardcode Stage C plugin "
            f"demo_router: {grep_proc.stdout}"
        )
