"""Cross-language Python vs TypeScript differential parity tests (SPI-18 & ADR-D5/D6)."""

from __future__ import annotations

import itertools
import json
import subprocess
from pathlib import Path

import pytest

from chipcompiler.diagnostics.jcs import (
    compute_diagnostic_fingerprint,
    compute_security_digest_jcs,
    jcs_canonicalize,
)
from chipcompiler.diagnostics.privacy import (
    project_diagnostic_for_audience,
    project_ecos_error_for_audience,
)
from chipcompiler.diagnostics.ranking import rank_diagnostics
from chipcompiler.engine.step.arbitration import resolve_attempt_outcome

ECC_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = ECC_ROOT / "contracts/fixtures/d5-arbitration-golden.json"
ERROR_CORE_DIST = ECC_ROOT.parent.parent / "ecc_web/packages/error-core/dist/index.js"


def _load_golden_cases() -> list[dict]:
    data = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    return data["cases"]


@pytest.mark.parametrize("case", _load_golden_cases(), ids=lambda c: c["id"])
def test_python_d5_arbitration_golden_and_permutations(case: dict) -> None:
    baseline = resolve_attempt_outcome(
        case["execution_facts"],
        case["stop_decisions"],
        case["committed_results"],
        case["resource_evidence"],
    ).to_dict()

    for key, expected_value in case["expected"].items():
        assert baseline[key] == expected_value, f"{case['id']}.{key}"

    for perm in itertools.permutations(case["stop_decisions"]):
        permuted = resolve_attempt_outcome(
            case["execution_facts"],
            list(perm),
            case["committed_results"],
            case["resource_evidence"],
        ).to_dict()
        assert permuted == baseline


def test_cross_language_python_vs_ts_d5_and_jcs_parity() -> None:
    """SPI-18: Verify byte-for-byte identical D5 & JCS outputs between Python ECC and TS
    @ecos/error-core.
    """
    assert ERROR_CORE_DIST.is_file(), f"Missing built @ecos/error-core dist at {ERROR_CORE_DIST}"

    cases = _load_golden_cases()
    jcs_samples = [
        {"b": 2, "a": -0.0, "nested": {"y": True, "x": "ECOS 中文 🚀"}},
        [1, 0, -0.0, 3.14159, True, False, None, 'quote"slash\\nl\n'],
        {"€": 1, "a": 2, "Z": 3, "a_1": 4},
        # P1-N01 RFC 8785 ES2015 boundary floats
        1e-6,
        1e-5,
        1e-7,
        1e20,
        1e21,
        1.0000000000000001e18,
        -1e-6,
        {"v1": 1e-6, "v2": 1e-5, "v3": 1.0000000000000001e18, "v4": 9007199254740991},
    ]
    fp_inputs = [
        {
            "code": "placement.area_or_density_infeasible",
            "scope": "step",
            "canonicalStepToken": "timing_optimization",
            "toolName": "sizer",
            "substage": "legalization",
            "terminationSignalOrType": None,
            "normalizedPublicFactSignature": {"observed_util_bp": 10344, "limit_bp": 9900},
        },
        {
            "code": "tool.segfault",
            "scope": "invocation",
            "canonicalStepToken": "routing",
            "toolName": "ecc-tools",
            "substage": "detailed_route",
            "terminationSignalOrType": "SIGSEGV",
            "normalizedPublicFactSignature": None,
        },
    ]

    node_script = f"""
import * as core from {json.dumps(str(ERROR_CORE_DIST))};
const payload = JSON.parse(await new Promise((resolve) => {{
  let buf = '';
  process.stdin.on('data', (c) => buf += c);
  process.stdin.on('end', () => resolve(buf));
}}));
const out = {{
  arbitration: payload.cases.map((c) => core.resolveAttemptOutcome(c)),
  jcs: payload.jcs_samples.map((s) => core.jcsCanonicalize(s)),
  fingerprints: payload.fp_inputs.map((f) => core.computeDiagnosticFingerprint(f)),
  securityDigests: payload.jcs_samples.map((s) => core.computeSecurityDigestJcs(s)),
}};
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        input=json.dumps({"cases": cases, "jcs_samples": jcs_samples, "fp_inputs": fp_inputs}),
        text=True,
        capture_output=True,
        check=True,
    )
    ts_out = json.loads(proc.stdout)

    # 1. Byte-for-byte D5 arbitration parity
    for idx, case in enumerate(cases):
        py_res = resolve_attempt_outcome(
            case["execution_facts"],
            case["stop_decisions"],
            case["committed_results"],
            case["resource_evidence"],
        ).to_dict()
        assert py_res == ts_out["arbitration"][idx], f"D5 parity mismatch on {case['id']}"

    # 2. Byte-for-byte RFC 8785 JCS & SHA-256 parity
    for idx, sample in enumerate(jcs_samples):
        assert jcs_canonicalize(sample) == ts_out["jcs"][idx]
        assert compute_security_digest_jcs(sample) == ts_out["securityDigests"][idx]

    # 3. Byte-for-byte v2 32-hex fingerprint parity
    for idx, fp_in in enumerate(fp_inputs):
        py_fp = compute_diagnostic_fingerprint(
            code=fp_in["code"],
            scope=fp_in["scope"],
            canonical_step_token=fp_in["canonicalStepToken"],
            tool_name=fp_in["toolName"],
            substage=fp_in["substage"],
            termination_signal_or_type=fp_in["terminationSignalOrType"],
            normalized_public_fact_signature=fp_in["normalizedPublicFactSignature"],
        )
        assert py_fp == ts_out["fingerprints"][idx]


def test_jcs_unsafe_integer_and_d5_invalid_input_parity() -> None:
    """P1-N01 & P1-N02: Both Python and TS reject unsafe integers in JCS and invalid D5 counters."""
    assert jcs_canonicalize(1e-6) == "0.000001"
    assert jcs_canonicalize(1e-5) == "0.00001"
    assert jcs_canonicalize(1.0000000000000001e18) == "1000000000000000100"
    with pytest.raises(ValueError):
        jcs_canonicalize(9007199254740993)
    with pytest.raises(ValueError):
        jcs_canonicalize(-9007199254740993)

    bad_d5 = {
        "execution_facts": {
            "attempt_id": "att_bad",
            "alive": False,
            "exit_kind": "posix_child",
            "raw_returncode": 1,
            "signal_number": None,
            "step_bound": True,
        },
        "stop_decisions": [],
        "committed_results": {"all_required_committed": False, "current_step_committed": False},
        "resource_evidence": {
            "oom_kill_delta": 0.5,
            "docker_oom_killed": False,
            "process_tree_isolated": True,
            "resource_domain_exclusive": True,
            "victim_identity_verified": False,
            "evidence_complete": True,
        },
    }
    with pytest.raises((ValueError, TypeError)):
        resolve_attempt_outcome(
            bad_d5["execution_facts"],
            bad_d5["stop_decisions"],
            bad_d5["committed_results"],
            bad_d5["resource_evidence"],
        )

    assert ERROR_CORE_DIST.is_file()
    check_script = f"""
import * as core from {json.dumps(str(ERROR_CORE_DIST))};
let d5Threw = false;
try {{
  core.resolveAttemptOutcome({json.dumps(bad_d5)});
}} catch (err) {{
  d5Threw = err instanceof RangeError || err instanceof TypeError;
}}
let bigintThrew = false;
try {{
  core.jcsCanonicalize(9007199254740993n);
}} catch (err) {{
  bigintThrew = err instanceof RangeError;
}}
process.stdout.write(JSON.stringify({{ d5Threw, bigintThrew }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", check_script],
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc.stdout) == {"d5Threw": True, "bigintThrew": True}


def test_ranking_and_privacy_projection() -> None:
    domain_rec = {
        "occurrence_id": "diag_domain_0001",
        "fingerprint": "v2:0123456789abcdef0123456789abcdef",
        "scope": "step",
        "category": "domain_gate",
        "code": "placement.area_or_density_infeasible",
        "severity": "blocker",
        "confidence": "confirmed",
        "origin": "native",
        "producer": {"rule_maturity": "canonical"},
        "correlation": {"attempt_id": "att_1", "step_id": "placement"},
        "relations": [],
        "summary": (
            "Failed at /nfs/home/secret/top.v with token=sk_live_secret_12345678 "
            "and ecc_pat_deadbeef12345678"
        ),
        "facts": {"observed_util_bp": 10344, "api_token": "secret12345"},
        "evidence": [
            {"type": "log", "artifact_ref": "step://p/log", "line": 1, "text": "raw stderr"},
            {"type": "metric", "artifact_ref": "step://p/m", "metric_key": "util", "observed": 103},
        ],
        "actions": [{"id": "auto_fix", "tier": "auto", "label_key": "k", "label_fallback": "f"}],
        "repro_ref": ".quarantine/att_1/repro/repro-manifest.v1.json",
        "privacy_tags": {
            "sensitivity": "public",
            "data_types": ["runtime", "metric"],
            "allowed_purposes": ["local_diagnostics", "support_export"],
            "handling": ["display"],
        },
        "extra_untrusted_secret": "ecc_pat_must_be_dropped_9999",
    }
    crash_rec = {
        **domain_rec,
        "occurrence_id": "diag_crash_0002",
        "category": "tool_crash",
        "code": "tool.segfault",
        "origin": "runtime_fact",
    }

    ranked = rank_diagnostics(
        [domain_rec, crash_rec],
        attempt_id="att_1",
        d5_primary_code="tool.segfault",
    )
    assert ranked.primary is not None
    assert ranked.primary["occurrence_id"] == "diag_crash_0002"

    exported = project_diagnostic_for_audience(domain_rec, "support_export")
    assert exported["fingerprint"] == domain_rec["fingerprint"]
    assert "/nfs/home/secret" not in exported["summary"]
    assert "sk_live_secret" not in exported["summary"]
    assert "ecc_pat_deadbeef" not in exported["summary"]
    assert "extra_untrusted_secret" not in exported
    assert "api_token" not in exported["facts"]
    assert exported["repro_ref"] is None
    assert exported["actions"] == []
    assert [e["type"] for e in exported["evidence"]] == ["metric"]

    # P0-N01: confidential diagnostic must never leak summary/facts/evidence to support_export
    confidential_rec = {
        **domain_rec,
        "privacy_tags": {
            "sensitivity": "confidential",
            "data_types": ["runtime"],
            "allowed_purposes": ["support_export"],
            "handling": ["display"],
        },
    }
    conf_exported = project_diagnostic_for_audience(confidential_rec, "support_export")
    assert conf_exported["summary"] == "[Redacted summary for placement.area_or_density_infeasible]"
    assert conf_exported["facts"] == {}
    assert conf_exported["evidence"] == []

    # Fail closed on redactor exception
    def boom(_text: str) -> str:
        raise RuntimeError("redactor failure")

    failed_redact = project_diagnostic_for_audience(domain_rec, "web_user", custom_redactor=boom)
    assert failed_redact["summary"] == "[Redacted summary for placement.area_or_density_infeasible]"
    assert failed_redact["fingerprint"] == domain_rec["fingerprint"]

    err_proj = project_ecos_error_for_audience(
        {
            "schema_version": 1,
            "occurrence_id": "err_1234567890",
            "code": "operation.compilation_failed",
            "category": "domain_gate",
            "retryable": False,
            "retry_mode": "with_changes",
            "message": "Failed on /secret/file.v with Bearer tok_secret_12345678",
        },
        "support_export",
    )
    assert "/secret/file.v" not in err_proj["message"]
    assert "tok_secret_12345678" not in err_proj["message"]
