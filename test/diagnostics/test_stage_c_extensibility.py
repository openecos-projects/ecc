"""Stage C Reverse Extensibility Test (v3.0 §6 / SPI-01..SPI-15).

Proves that a brand-new EDA router adapter + local diagnostic rules + optional
FlowCatalog step + `layout_marker` evidence + reused safe action integrates
end-to-end across ECC kernel, Python diagnostics, TypeScript `@ecos/error-core`,
and `ecc-benchmark-suite` with ZERO edits to any core kernel or consumer repo.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.catalog import (
    FlowStepDescriptor,
    build_default_flow_catalog,
    resolve_flow_plan,
)
from chipcompiler.diagnostics.model import (
    DiagnosticRecord,
    build_diagnostic_record,
    make_action,
)
from chipcompiler.diagnostics.privacy import project_diagnostic_for_audience
from chipcompiler.diagnostics.ranking import rank_diagnostics
from chipcompiler.engine.step.arbitration import resolve_attempt_outcome
from chipcompiler.tools.protocol import ToolManifest
from chipcompiler.tools.registry import list_tool_manifests

REPOS_ROOT = Path(__file__).resolve().parents[4]


class DemoRouterExtractor:
    """Synthetic plugin router extractor backed strictly by local diagnostic rules."""

    def __init__(self, rules_path: Path) -> None:
        self.rules = json.loads(rules_path.read_text(encoding="utf-8"))

    def extract(self, step_name: str, stderr_text: str) -> DiagnosticRecord:
        matched = next(
            (r for r in self.rules["rules"] if r["contains"] in stderr_text),
            None,
        )
        assert matched is not None
        return build_diagnostic_record(
            code=matched["code"],
            summary=matched["summary"],
            scope="step",
            severity="error",
            confidence="confirmed",
            component="ecc",
            adapter="demo_router_adapter",
            tool="demo_router",
            tool_version="1.0.0",
            rule_id=matched["rule_id"],
            rule_maturity="reviewed",
            cause_step=step_name,
            correlation={"step_id": step_name, "workspace_id": "ws_ext"},
            facts={
                "via_stack": "M3_M4",
                "secret_token": "ecc_pat_0123456789abcdef0123456789abcdef",
                "source_path": "/nfs/private/tenant/rtl/top.v",
            },
            evidence=[
                {
                    "type": "layout_marker",
                    "coordinate_space": "design_dbu",
                    "dbu_per_micron": 1000,
                    "bbox": [120500, 240000, 128000, 248500],
                    "generation_id": "gen_demo_001",
                    "layer": "M3",
                    "summary": "Blocked via stack M3-M4 at /nfs/private/tenant/rtl/top.v",
                }
            ],
            actions=[
                make_action(
                    id="action.open_step_log",
                    tier="guided",
                    label_key="action.open_step_log",
                    label_fallback="Inspect demo_router step log",
                    ui_target="step_log",
                    params={"step": step_name},
                )
            ],
        )


def test_stage_c_reverse_extensibility_zero_kernel_edits(tmp_path: Path) -> None:
    # 1. Local plugin diagnostic-rules.v1.json (no central enum edit required).
    rules_path = tmp_path / "diagnostic-rules.v1.json"
    rules_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tool_id": "demo_router",
                "rules": [
                    {
                        "rule_id": "demo_router.via_stack_blocked",
                        "contains": "VIA_STACK_BLOCKED",
                        "code": "route.demo_router_via_stack_blocked",
                        "summary": "Demo router via stack blocked on M3-M4",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 2. Register plugin tool manifest via SPI (zero hardcoded tool name in kernel).
    plugin_manifest = ToolManifest(
        tool_id="demo_router",
        package="chipcompiler.tools.demo_router",
        kind="third_party",
        capabilities=("routing.via_polish@1",),
        adapter_entrypoint="chipcompiler.tools.demo_router.adapter:DemoRouterAdapter",
        extractor_entrypoint="chipcompiler.tools.demo_router.extractor:DemoRouterExtractor",
        rules_path=str(rules_path),
    )
    manifests = list_tool_manifests(extra_manifests=(plugin_manifest,))
    assert any(m.tool_id == "demo_router" for m in manifests)

    # 3. Declare optional step purely through FlowCatalog extension (zero static step table edit).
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
    plan_default = resolve_flow_plan(catalog)
    assert "demo_via_polish" in plan_default.optional_steps
    plan = resolve_flow_plan(catalog, enable_optional={"demo_via_polish"})
    assert "demo_via_polish" in plan.required_steps
    assert plan.step_providers["demo_via_polish"] == "demo_router"

    # 4. Emit DiagnosticRecord v2 with layout_marker + reused safe action.
    extractor = DemoRouterExtractor(rules_path)
    diag = extractor.extract("demo_via_polish", "ERROR: VIA_STACK_BLOCKED at (120.5, 240.0)")
    assert diag["schema_version"] == 2
    assert diag["code"] == "route.demo_router_via_stack_blocked"
    assert diag["fingerprint"].startswith("v2:")
    assert diag["evidence"][0]["type"] == "layout_marker"

    # 5. Kernel D5 arbitration & D6 ranking handle plugin code with zero hardcoding.
    arb = resolve_attempt_outcome(
        execution_facts={
            "attempt_id": "att-demo-1",
            "alive": False,
            "exit_kind": "posix_child",
            "raw_returncode": 1,
            "signal_number": None,
            "step_bound": True,
            "domain_failure_code": diag["code"],
            "domain_failure_confidence": "confirmed",
        },
        stop_decisions=[],
        committed_results={"all_required_committed": False, "current_step_committed": False},
        resource_evidence={
            "oom_kill_delta": 0,
            "docker_oom_killed": False,
            "process_tree_isolated": True,
            "resource_domain_exclusive": True,
            "victim_identity_verified": False,
            "evidence_complete": True,
        },
    )
    assert arb.job_status == "failed"
    assert arb.primary_code == "route.demo_router_via_stack_blocked"
    ranked = rank_diagnostics([diag])
    assert ranked.primary is not None
    assert ranked.primary["code"] == "route.demo_router_via_stack_blocked"

    # 6. ExportSafe 4D privacy projection strips secrets & host paths without breaking code.
    export_safe = project_diagnostic_for_audience(diag, "support_export")
    serialized = json.dumps(export_safe)
    assert "/nfs/private/tenant" not in serialized
    assert "ecc_pat_" not in serialized
    assert export_safe["code"] == "route.demo_router_via_stack_blocked"

    # 7. TypeScript `@ecos/error-core` decodes, validates, ranks, and projects the brand-new plugin
    #    diagnostic identically with ZERO code changes to ecc_web or ecos-studio!
    ts_check = (
        "import { decodeDiagnosticInput, rankDiagnostics, projectDiagnosticForAudience } "
        "from './packages/error-core/dist/index.js';"
        "const raw = JSON.parse(process.argv[1]);"
        "const decoded = decodeDiagnosticInput(raw);"
        "if (decoded.status !== 'native' || !decoded.record) { console.error(decoded); process.exit(2); }"
        "const ranked = rankDiagnostics([decoded.record]);"
        "const primary = ranked.primary;"
        "const safe = projectDiagnosticForAudience(primary, 'support_export');"
        "console.log(JSON.stringify({ code: primary.code, evidenceType: primary.evidence[0]?.type, safe }));"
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
    assert ts_out["code"] == "route.demo_router_via_stack_blocked"
    assert ts_out["evidenceType"] == "layout_marker"
    assert "ecc_pat_" not in json.dumps(ts_out["safe"])
    assert "/nfs/private/tenant" not in json.dumps(ts_out["safe"])

    # 8. `ecc-benchmark-suite` evaluates dynamic flow plans cleanly (no hardcoded 21-step assumption).
    bench_root = REPOS_ROOT / "ecc-benchmark-suite"
    if bench_root.is_dir():
        sys.path.insert(0, str(bench_root))
        try:
            from framework.quality import outcome, retry_for  # type: ignore

            steps = [{"name": s, "state": "Success"} for s in plan_default.required_steps]
            steps.append({"name": "demo_via_polish", "state": "Skipped"})
            res = outcome(
                attempt={
                    "exit_code": 0,
                    "oom": False,
                    "resource_stop": None,
                    "step_failures": [],
                    "errors": [],
                    "required_steps": list(plan_default.required_steps),
                    "systemd_result": "success",
                },
                quality={
                    "setup_wns_ns": 0.1,
                    "hold_wns_ns": 0.05,
                    "setup_tns_ns": 0.0,
                    "hold_tns_ns": 0.0,
                    "setup_nvp": 0,
                    "hold_nvp": 0,
                    "drc_count": 0,
                    "lvs_count": 0,
                },
                blockers=set(),
                steps=steps,
                checklist="passed",
                artifacts={"out.gds": 100, "out.lef": 100, "out.lib": 100},
                cts={"cts.rpt": 10},
            )
            assert res == "harden_success"
            # Exit 24 (native crash) triggers zero blind retries.
            assert retry_for(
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
            ) is None
        finally:
            sys.path.remove(str(bench_root))
