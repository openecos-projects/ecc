"""Comprehensive Stage B tests covering SPI-01..17, FI-15, ADR-D2, ADR-D7, §1.4 crash closure,
DreamPlace 9-predicate CAS, and Kepler-Formal.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.core.exit_codes import (
    EXIT_CONTRACT_INCOMPATIBLE,
    EXIT_OOM_KILLED,
    EXIT_TIMEOUT,
    EXIT_TOOL_CRASH,
    exit_code_for_arbitration,
)
from chipcompiler.data.flow.catalog import (
    FlowCatalog,
    FlowStepDescriptor,
    build_default_flow_catalog,
    resolve_flow_plan,
)
from chipcompiler.diagnostics.model import ContractError, ToolLoadError
from chipcompiler.engine.step.arbitration import resolve_attempt_outcome
from chipcompiler.engine.step.managed import (
    InvocationSpec,
    ProcessManagedToolRunner,
    inspect_core_dump_policy,
)
from chipcompiler.engine.step.repro import run_repro
from chipcompiler.engine.storage.generations import (
    ArtifactResolver,
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
    probe_nfs_lock_capability,
)
from chipcompiler.engine.storage.schema_probe import (
    assert_workspace_schema_compatible_readonly,
)
from chipcompiler.tools.ecc_dreamplace.fallback import (
    DreamPlaceFallbackPolicy,
    PersistentFallbackSlotStore,
)
from chipcompiler.tools.kepler_formal.extractor import classify_kepler_formal_output
from chipcompiler.tools.protocol import (
    BoundCapabilities,
    ExtractionContext,
    Finding,
    ResolvedFailure,
    StepReport,
    ToolCapabilityProvision,
    ToolManifest,
    normalize_finding_to_diagnostic,
    safe_run_extractor,
)
from chipcompiler.tools.registry import (
    list_tool_manifests,
    load_tool_adapter,
    resolve_capability_providers,
    resolve_extractor_for_version,
)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_fi15_prewrite_readonly_schema_probe_zero_mutations(tmp_path: Path) -> None:
    """FI-15: Old Alpha v1/v2 or state.json workspace returns exit 23 with ZERO file mutations."""
    project = tmp_path / "proj"
    ws = project / "default"
    (ws / "home").mkdir(parents=True)
    (project / "ecc.toml").write_text("[design]\ntop_module = 'top'\n", encoding="utf-8")
    (ws / "home" / "flow.json").write_text(
        json.dumps({"schema_version": 1, "steps": []}), encoding="utf-8"
    )

    before = _snapshot_tree(project)
    with pytest.raises(ContractError) as exc_info:
        assert_workspace_schema_compatible_readonly(project, ws)
    assert exc_info.value.exit_code == EXIT_CONTRACT_INCOMPATIBLE
    assert _snapshot_tree(project) == before

    # Legacy state.json workspace also fails closed with exit 23 & zero mutations
    ws2 = project / "old_state"
    ws2.mkdir()
    (ws2 / "state.json").write_text("{}", encoding="utf-8")
    before2 = _snapshot_tree(ws2)
    with pytest.raises(ContractError) as exc2:
        assert_workspace_schema_compatible_readonly(project, ws2)
    assert exc2.value.exit_code == EXIT_CONTRACT_INCOMPATIBLE
    assert _snapshot_tree(ws2) == before2


def test_spi_registry_discovery_untrusted_rejection_and_version_extractors() -> None:
    """SPI-01, SPI-02, SPI-03, SPI-04, SPI-16, SPI-17."""
    manifests = list_tool_manifests()
    assert len(manifests) == 7
    assert {m.tool_id for m in manifests} == {
        "ecc",
        "sizer",
        "dreamplace",
        "placeopt",
        "yosys",
        "kepler_formal",
        "klayout",
    }

    # SPI-01 / SPI-02: capability discovery with second provider added dynamically without touching
    # core
    extra = ToolManifest(
        tool_id="placer_v3",
        distribution="in_tree",
        ownership="first_party",
        adapter_api=1,
        entry="chipcompiler.tools.ecc_dreamplace.adapter:DreamPlaceToolAdapter",
        db_lifetime="per_step",
        provides=(
            ToolCapabilityProvision(
                capability="placement.global",
                major=1,
                transport="native",
                result_protocol="tool-result.v1",
                extractor="default",
            ),
        ),
    )
    providers = resolve_capability_providers("placement.global@1", extra_manifests=(extra,))
    assert {p.tool_id for p in providers} == {"dreamplace", "placeopt", "placer_v3"}

    # SPI-04: unknown tool raises typed ToolLoadError (never returns None)
    with pytest.raises(ToolLoadError) as unknown_err:
        load_tool_adapter("nonexistent_tool")
    assert unknown_err.value.code == "tool.unknown"

    # SPI-17: untrusted entrypoint outside chipcompiler.tools.* refused with zero execution
    evil = ToolManifest(
        tool_id="evil_plugin",
        distribution="in_tree",
        ownership="third_party",
        adapter_api=1,
        entry="os:system",
        db_lifetime="per_step",
        provides=(
            ToolCapabilityProvision(
                capability="routing.detailed",
                major=1,
                transport="exec",
                result_protocol="adapter_log",
                extractor="default",
            ),
        ),
    )
    with pytest.raises(ToolLoadError) as evil_err:
        load_tool_adapter("evil_plugin", extra_manifests=(evil,))
    assert evil_err.value.code == "tool.untrusted_entrypoint"
    assert evil_err.value.exit_code == EXIT_CONTRACT_INCOMPATIBLE

    # P1-N04: FlowCatalog dependency closure, cycle rejection, duplicate rejection, and provider
    # check
    catalog = build_default_flow_catalog()
    plan_skip_routing = resolve_flow_plan(catalog, skip_steps={"routing"}, validate_providers=True)
    for excluded in (
        "routing",
        "filler",
        "rcx",
        "sta",
        "drc",
        "lvs",
        "post_route_lec",
        "gds_preview",
    ):
        assert excluded not in plan_skip_routing.required_steps
        assert excluded not in plan_skip_routing.step_order
    assert "timing_optimization" in plan_skip_routing.required_steps

    with pytest.raises(ValueError, match="cycle"):
        resolve_flow_plan(
            FlowCatalog(
                flow_name="cyclic",
                steps=(
                    FlowStepDescriptor("a", "a", "cap.a@1", "ecc", depends_on=("b",)),
                    FlowStepDescriptor("b", "b", "cap.b@1", "ecc", depends_on=("a",)),
                ),
            )
        )
    with pytest.raises(ValueError, match="Duplicate"):
        resolve_flow_plan(
            FlowCatalog(
                flow_name="dup",
                steps=(
                    FlowStepDescriptor("a", "a", "cap.a@1", "ecc"),
                    FlowStepDescriptor("a", "a", "cap.a@1", "ecc"),
                ),
            )
        )

    # SPI-03 / SPI-16: version-bound extractors do not cross-contaminate
    class ExtV1:
        def extract(self, source, context):
            return ()

    class ExtV2:
        def extract(self, source, context):
            return ()

    e1, e2 = ExtV1(), ExtV2()
    table = {"1.*": e1, "2.*": e2}
    assert resolve_extractor_for_version(table, "1.4.2") is e1
    assert resolve_extractor_for_version(table, "2.0.1") is e2


def test_spi05_06_07_14_protocol_rules_and_safe_extractor() -> None:
    """Verify SPI-05/06/07/14: truthiness, experimental tier, unregistered rules, and bounds."""
    step_report = StepReport(step_id="routing", attempt_id="att_1", tool_id="ecc", status="ok")
    with pytest.raises(TypeError, match="implicit truthiness"):
        bool(step_report)

    ctx = ExtractionContext(
        step_id="timing_optimization",
        attempt_id="att_2",
        tool_id="sizer",
        tool_version="0.1.0-alpha",
        adapter="ecc_sizer",
        local_rules={
            "hold.no_legal_buffer": {
                "canonical_code": "sta.hold_repair_infeasible",
                "rule_maturity": "experimental",
            }
        },
    )

    # SPI-06: experimental rule strips auto actions
    exp_diag = normalize_finding_to_diagnostic(
        Finding(
            rule_id="hold.no_legal_buffer",
            rule_version=1,
            summary="No legal buffer for hold violation",
            actions=(
                {"id": "auto_fix", "tier": "auto", "label_key": "k", "label_fallback": "Fix"},
            ),
        ),
        ctx,
    )
    assert exp_diag["code"] == "sta.hold_repair_infeasible"
    assert exp_diag["producer"]["rule_maturity"] == "experimental"
    assert exp_diag["actions"] == []

    # SPI-07: unregistered local rule_id -> tool.protocol_violation
    unreg_diag = normalize_finding_to_diagnostic(
        Finding(rule_id="sizer.invented_secret_rule", rule_version=1, summary="oops"),
        ctx,
    )
    assert unreg_diag["code"] == "tool.protocol_violation"

    # SPI-14: extractor exception caught safely and does not drop termination_refs
    class CrashingExtractor:
        def extract(self, source, context):
            raise RuntimeError("parser exploded")

    recs = safe_run_extractor(
        CrashingExtractor(),
        {},
        ctx,
        termination_refs=("term_att_2_inv_1",),
    )
    assert len(recs) == 1
    assert recs[0]["code"] == "engine.extractor_failed"
    assert recs[0]["termination_refs"] == ["term_att_2_inv_1"]


def test_managed_runner_crash_repro_and_spi13_multipass(tmp_path: Path) -> None:
    """§1.4 ManagedToolRunner crash closure + repro-manifest.v1.json + ecc repro + SPI-13."""
    runner = ProcessManagedToolRunner()
    staging = tmp_path / "10_timing_optimization" / ".staging" / "att_crash"
    quarantine = tmp_path / "10_timing_optimization" / ".quarantine" / "att_crash"
    staging.mkdir(parents=True)

    # Spawn a real child that self-aborts via SIGABRT (no core dump written, RLIMIT_CORE=0)
    spec = InvocationSpec(
        argv=(sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGABRT)"),
        cwd=staging,
        step_id="timing_optimization",
        step_kind="timing_optimization",
        capability="timing.repair@1",
        tool_id="sizer",
        tool_version="0.1.0-alpha",
        attempt_id="att_crash",
        invocation_id="inv_02",
        pass_id="hold_fix",
        expects_tool_result_json=True,
        tool_result_path=staging / "tools" / "hold_fix" / "inv_02" / "tool-result.v1.json",
        quarantine_dir=quarantine,
    )
    report = runner.invoke(spec)

    # SPI-05: InvocationReport forbids implicit truthiness
    with pytest.raises(TypeError, match="implicit truthiness"):
        bool(report)

    assert report.signal_number == 6
    assert report.signal_name == "SIGABRT"
    assert report.termination_record_path.is_file()
    assert report.repro_manifest_path is not None and report.repro_manifest_path.is_file()

    # D5 arbitration projects EXIT_TOOL_CRASH (24)
    res = resolve_attempt_outcome(
        {
            "attempt_id": "att_crash",
            "alive": False,
            "exit_kind": "posix_child",
            "raw_returncode": report.raw_returncode,
            "signal_number": report.signal_number,
            "step_bound": True,
        },
        [],
        {"all_required_committed": False, "current_step_committed": False},
        {
            "oom_kill_delta": 0,
            "docker_oom_killed": False,
            "process_tree_isolated": True,
            "resource_domain_exclusive": True,
            "victim_identity_verified": False,
            "evidence_complete": True,
        },
    )
    assert res.primary_code == "tool.abort"
    assert exit_code_for_arbitration(res) == EXIT_TOOL_CRASH

    # `ecc repro` dry-run writes ZERO files anywhere (P1-N06); real run reproduces SIGABRT in
    # isolated sandbox!
    repro_out = tmp_path.parent / f"sandbox_repro_{tmp_path.name}"
    repro_dry = run_repro(tmp_path, "att_crash", out_dir=repro_out, dry_run=True)
    assert repro_dry["status"] == "dry_run"
    assert repro_dry["workspace_mutated"] is False
    assert repro_dry["tool_digest_matched"] is True
    assert not repro_out.exists()

    before_ws = _snapshot_tree(tmp_path)
    repro_real = run_repro(tmp_path, "att_crash", out_dir=repro_out, dry_run=False)
    assert repro_real["status"] == "reproduced"
    assert repro_real["signal_number"] == 6
    assert repro_real["workspace_mutated"] is False
    assert (repro_out / "repro-manifest.v1.json").is_file()
    assert _snapshot_tree(tmp_path) == before_ws

    # Core dump pipe policy check (reads real rlimit, fails closed when unreadable)
    pipe_policy = inspect_core_dump_policy(
        core_pattern_text="|/usr/lib/systemd/systemd-coredump %P",
        rlimit_core=(0, 0),
    )
    assert pipe_policy.pipe_collector_detected is True
    assert pipe_policy.rlimit_core_zero is True
    assert pipe_policy.safe is False
    safe_policy = inspect_core_dump_policy(core_pattern_text="core", rlimit_core=(0, 0))
    assert safe_policy.safe is True
    assert safe_policy.rlimit_core_zero is True

    # P0-14: ONLY independent wait-status raw_returncode can confirm fatal signal — arbitrary text
    # NEVER confirms!
    from chipcompiler.data.step.failure import confirmed_fatal_signal

    assert confirmed_fatal_signal("worker exited with code -40.") is None
    assert confirmed_fatal_signal("hello exited with code -4") is None
    assert confirmed_fatal_signal("worker exited with code -4.", raw_returncode=-4) == (
        4,
        "SIGILL",
        "tool.illegal_instruction",
    )
    assert confirmed_fatal_signal("ignored text", raw_returncode=-11) == (
        11,
        "SIGSEGV",
        "tool.segfault",
    )

    # SPI-13: Sizer multi-pass: pass 1 ok (full schema-compliant tool-result.v1.json) + pass 2 crash
    # -> crashed!
    adapter = load_tool_adapter("sizer", check_dependency=False)
    p1_tr = staging / "tools" / "setup_fix" / "inv_01" / "tool-result.v1.json"
    p1_payload = {
        "schema_version": 1,
        "attempt_id": "att_mp",
        "invocation_id": "inv_01",
        "pass_id": "setup_fix",
        "tool_id": "sizer",
        "status": "ok",
        "observations": [],
        "artifacts": [],
    }
    p1_code = (
        f"import json, pathlib; p = pathlib.Path({str(p1_tr)!r}); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        f"p.write_text(json.dumps({p1_payload!r}))"
    )
    prepared = adapter.prepare(
        {
            "staging_dir": str(staging),
            "attempt_id": "att_mp",
            "step_id": "timing_optimization",
            "quarantine_dir": str(quarantine),
            "passes": [
                {
                    "pass_id": "setup_fix",
                    "invocation_id": "inv_01",
                    "argv": [sys.executable, "-c", p1_code],
                },
                {
                    "pass_id": "hold_fix",
                    "invocation_id": "inv_02",
                    "argv": [
                        sys.executable,
                        "-c",
                        "import os, signal; os.kill(os.getpid(), signal.SIGABRT)",
                    ],
                },
            ],
        },
        {},
    )
    step_rep = adapter.execute(prepared, runner)
    assert step_rep.status == "crashed"
    assert len(step_rep.invocations) == 2


def test_adr_d2_generations_nfs_probe_reader_pin_and_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-D2: 5-step commit, NFS nolock fail-closed, ReaderPin atomic mutex, 3-class GC, resume."""
    step_dir = tmp_path / "11_routing_ecc"
    store = GenerationStore(step_dir, "routing")

    # NFS nolock / local_lock=all AND unmatched mount MUST fail-closed without external distributed
    # mutex
    fake_mounts = (
        f"10.0.0.1:/export {step_dir.resolve().parent} nfs4 rw,nolock,local_lock=all 0 0\n"
    )
    probe = probe_nfs_lock_capability(
        step_dir, proc_mounts_text=fake_mounts, has_distributed_mutex=False
    )
    assert probe.is_nfs is True
    assert probe.has_cross_host_flock is False
    with pytest.raises(GenerationCommitError):
        store.prepare_staging("att_nfs_blocked", proc_mounts_text=fake_mounts)

    # Unmatched mount table MUST also fail closed (P0-N04)
    unmatched_probe = probe_nfs_lock_capability(
        step_dir, proc_mounts_text="/dev/sda1 /unrelated ext4 rw 0 0\n"
    )
    assert unmatched_probe.has_cross_host_flock is False

    # With external distributed mutex, NFS mount is allowed
    probe_ok = probe_nfs_lock_capability(
        step_dir, proc_mounts_text=fake_mounts, has_distributed_mutex=True
    )
    assert probe_ok.has_cross_host_flock is True

    # Opt-in env var allows external single-writer coordinators (e.g. ecc_web),
    # while explicit has_distributed_mutex=False still fails closed.
    monkeypatch.setenv("ECC_STORAGE_EXTERNAL_MUTEX", "1")
    assert probe_nfs_lock_capability(step_dir, proc_mounts_text=fake_mounts).has_cross_host_flock
    assert not probe_nfs_lock_capability(
        step_dir, proc_mounts_text=fake_mounts, has_distributed_mutex=False
    ).has_cross_host_flock
    monkeypatch.delenv("ECC_STORAGE_EXTERNAL_MUTEX", raising=False)

    # Commit generation A, verify persistent head.json & cross-process ReaderPin on A, then commit B
    # (retiring A)
    stg_a = store.prepare_staging("att_A")
    (stg_a / "design.def").write_text("VERSION 5.8 ; END DESIGN\n", encoding="utf-8")
    commit_a = store.commit_generation("att_A", upstream_generation_ids={"cts": "cts_1"})
    assert store.head_path.is_file()
    head_a = store.read_head()
    assert head_a is not None and head_a.active_generation_id == "att_A"
    pin_a = store.pin_registry.acquire_pin("att_A", reader_instance_id="viewer_1")

    # Separate GenerationStore instance (simulating another process!) sees persistent Head &
    # ReaderPin!
    peer_store = GenerationStore(step_dir, "routing")
    peer_head_a = peer_store.read_head()
    assert peer_head_a is not None and peer_head_a.active_generation_id == "att_A"
    assert "att_A" in peer_store.pin_registry.protected_generations()

    stg_b = store.prepare_staging("att_B")
    (stg_b / "design.def").write_text("VERSION 5.8 ; UPDATED ; END DESIGN\n", encoding="utf-8")
    store.commit_generation(
        "att_B",
        upstream_generation_ids={"cts": "cts_1"},
        previous_active_generation_id="att_A",
    )
    head_b = store.read_head()
    assert head_b is not None and head_b.active_generation_id == "att_B"

    # Retiring generation A refuses any NEW ReaderPin (snapshot_expired)
    with pytest.raises(Exception, match="not active"):
        store.pin_registry.acquire_pin("att_A", reader_instance_id="viewer_2")

    # Mark a 3rd generation C (with valid manifest) as COMMIT_UNCERTAIN -> GC must protect A
    # (pinned), B (active), C (uncertain)
    att_c_dir = store.generations_root / "att_C"
    att_c_dir.mkdir(parents=True)
    (att_c_dir / "artifact-manifest.v1.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "routing",
                "attempt_id": "att_C",
                "writer_generation": 3,
                "upstream_generation_ids": {},
                "files": [],
            }
        ),
        encoding="utf-8",
    )
    store.pin_registry.mark_commit_uncertain("att_C")

    deleted, retained = store.collect_garbage()
    assert deleted == []
    assert set(retained) == {"att_A", "att_B", "att_C"}

    # Once viewer_1 releases pin_a, GC deletes ONLY att_A while keeping att_B & att_C
    store.pin_registry.release_pin(pin_a)
    deleted2, retained2 = store.collect_garbage()
    assert deleted2 == ["att_A"]
    assert set(retained2) == {"att_B", "att_C"}

    # ArtifactResolver + resume eligibility
    resolver = ArtifactResolver(store)
    assert resolver.resolve("att_B", "design.def").is_file()
    assert resolver.verify_integrity("att_B") is True
    assert (
        evaluate_resume_eligibility(
            store,
            active_generation_id="att_B",
            expected_upstream_generations={"cts": "cts_1"},
            required_relative_paths=("design.def",),
        ).eligible
        is True
    )
    assert (
        evaluate_resume_eligibility(
            store,
            active_generation_id="att_B",
            expected_upstream_generations={"cts": "cts_2"},
        ).eligible
        is False
    )
    _ = commit_a


def test_dreamplace_9_predicate_persistent_cas_fallback(tmp_path: Path) -> None:
    """§1.4 DreamPlace strict 9-predicate GPU->CPU 1-time fallback with persistent CAS slot."""
    policy = DreamPlaceFallbackPolicy()
    base_failure = ResolvedFailure(
        root_execution_id="exec_1",
        step_id="placement",
        attempt_id="att_gpu_1",
        tool_id="dreamplace",
        phase="gpu_initialization",
        solver_started=False,
        trusted_typed_gpu_failure=True,
        independent_native_crash=False,
        kernel_oom_killed=False,
        effective_stop=False,
    )
    base_caps = BoundCapabilities(fallback_already_used=False, budget_and_deadline_available=True)

    proposal = policy.propose(base_failure, base_caps)
    assert proposal is not None
    assert proposal.target_backend == "cpu"
    assert proposal.slot_key == ("exec_1", "placement", "gpu_to_cpu")
    assert proposal.preserved_impact == "degraded"

    # Violating ANY of the 9 predicates must return None!
    invalid_cases = [
        (ResolvedFailure(**{**base_failure.__dict__, "tool_id": "sizer"}), base_caps),
        (ResolvedFailure(**{**base_failure.__dict__, "phase": "global_placement"}), base_caps),
        (
            ResolvedFailure(**{**base_failure.__dict__, "trusted_typed_gpu_failure": False}),
            base_caps,
        ),
        (ResolvedFailure(**{**base_failure.__dict__, "solver_started": True}), base_caps),
        (ResolvedFailure(**{**base_failure.__dict__, "independent_native_crash": True}), base_caps),
        (ResolvedFailure(**{**base_failure.__dict__, "kernel_oom_killed": True}), base_caps),
        (ResolvedFailure(**{**base_failure.__dict__, "effective_stop": True}), base_caps),
        (
            base_failure,
            BoundCapabilities(fallback_already_used=True, budget_and_deadline_available=True),
        ),
        (
            base_failure,
            BoundCapabilities(fallback_already_used=False, budget_and_deadline_available=False),
        ),
    ]
    for f, c in invalid_cases:
        assert policy.propose(f, c) is None

    # Persistent CAS slot strictly allows 1 acquisition only across retries/restarts
    slots = PersistentFallbackSlotStore(tmp_path / "cas")
    assert (
        slots.try_acquire_slot(
            proposal, new_attempt_id="att_cpu_2", original_failure_attempt_id="att_gpu_1"
        )
        is True
    )
    assert slots.is_consumed(proposal.slot_key) is True
    assert (
        slots.try_acquire_slot(
            proposal, new_attempt_id="att_cpu_3", original_failure_attempt_id="att_gpu_1"
        )
        is False
    )


def test_kepler_formal_unbounded_log_and_strict_classification() -> None:
    """Third-party kepler-formal adapter handles >128 KiB logs, --dump-only, and SEC exit=0/1."""
    huge_padding = "INFO: miter cone progress line\n" * 6000  # > 180 KiB (well beyond 64 KiB!)
    equiv = classify_kepler_formal_output(
        "Verification: Equivalent\n" + huge_padding + "\nNo difference was found.\n", 0
    )
    assert equiv.verdict == "Equivalent" and equiv.proven is True

    # Difference outranks any proof marker
    diff = classify_kepler_formal_output("No difference was found.\nDifference was found.\n", 0)
    assert diff.verdict == "Different" and diff.proven is False

    # SEC exit=0 without proof marker NEVER passes
    false_pass = classify_kepler_formal_output("INFO: finished\n", 0)
    assert false_pass.verdict == "Inconclusive" and false_pass.proven is False

    # SEC exit=1 PartiallyProved
    partial = classify_kepler_formal_output("Verification: PartiallyProved\n", 1)
    assert partial.verdict == "PartiallyProved" and partial.proven is False

    # --dump-only -> Exported
    exported = classify_kepler_formal_output(
        "Dumped miter\n", 0, argv=("kepler-formal", "--dump-only")
    )
    assert exported.verdict == "Exported"


def test_cli_capabilities_json_and_exit_code_projection(capsys) -> None:
    rc = cli_main.run(["capabilities", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert len(payload["tools"]) == 7
    assert "default_plan" in payload

    assert (
        exit_code_for_arbitration(
            {
                "job_status": "oom_killed",
                "primary_code": "resource.oom_killed",
                "confidence": "confirmed",
            }
        )
        == EXIT_OOM_KILLED
    )
    assert (
        exit_code_for_arbitration(
            {
                "job_status": "timeout",
                "primary_code": "resource.step_timeout",
                "confidence": "confirmed",
            }
        )
        == EXIT_TIMEOUT
    )
