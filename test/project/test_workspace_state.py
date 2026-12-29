"""Workspace projections must not load, lock, repair, or trust another workspace."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.cli.inspection.discovery import CORRUPT_FLOW_JSON, get_run_status, read_flow_json
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.flow.policy import ledger_category
from chipcompiler.data.step.results import STATE_FILE, persist_step_results, results_digest
from chipcompiler.project import process_control, runtime_processes, workspace_state
from chipcompiler.project.manifest import ProjectManifest, load_manifest
from chipcompiler.project.manifest_refresh import manifest_status_of
from chipcompiler.project.manifest_write import build_project_document
from chipcompiler.project.runtime_processes import (
    ProcessIdentity,
    RuntimeProcessError,
    build_runtime_entry,
    default_log_path,
)
from chipcompiler.project.workspace_state import (
    FlowLedgerReadResult,
    FlowLedgerState,
    RuntimeProcessState,
    compute_flow_run_status,
    project_workspace_state,
    read_workspace_flow_ledger,
)
from test.flow_fixture import current_flow_document

RUN_ID = "bbbbbbbb-1234-4321-9876-0123456789ab"
EXECUTION = {"execution": {"schema_version": 1, "run_id": RUN_ID}}


@pytest.fixture
def root(tmp_path):
    return tmp_path / "ws"


@pytest.fixture
def manifest(tmp_path) -> ProjectManifest:
    document = build_project_document(str(tmp_path), design_name="gcd", base_design={})
    document["workspaces"] = [
        {
            "workspace_id": "ws",
            "workspace_path": "ws",
            "start_step": "synthesis",
            "end_step": "harden",
            "status": "not_started",
        }
    ]
    (tmp_path / "project.json").write_text(json.dumps(document))
    return load_manifest(str(tmp_path))


@pytest.fixture
def registered(manifest, root):
    record = build_runtime_entry(
        manifest.project_dir,
        root,
        run_id=RUN_ID,
        runtime_id="ecc-test",
        log_path=default_log_path(RUN_ID),
        identity=ProcessIdentity(42, 42, "123", "boot", "host"),
        started_at=1.0,
    )
    manifest.raw["runtime_processes"] = {"ws": record}
    return manifest


def _step(state="Success", name="routing", **fields):
    return {"name": name, "tool": "ecc", "state": state, **fields}


def _write(root: Path, document: object) -> Path:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    path = home / "flow.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _with_results(
    root: Path, raw="Success", stored="Invalid", *, run_markers=None, **fields
) -> Path:
    document = current_flow_document([_step(raw, **fields)])
    steps = document.get("steps", [])
    document[STEP_RESULTS_DIGEST_FIELD] = results_digest(steps)
    _write(root, document)
    path = root / steps[0]["directory"] / STATE_FILE
    path.parent.mkdir()
    persist_step_results(root, [{**steps[0], "state": stored, "info": run_markers}])
    return path


def test_startup_imports_no_cli_engine_or_data(root, manifest):
    _write(root, current_flow_document([_step("Ongoing", info=EXECUTION)]))
    code = """
import sys
from chipcompiler.project import workspace_state
heavy = ('chipcompiler.cli', 'chipcompiler.engine', 'chipcompiler.data')
assert not [name for name in sys.modules if name.startswith(heavy)]
from chipcompiler.project.manifest import load_manifest
project = load_manifest(sys.argv[1])
state = workspace_state.project_workspace_state(project, project.workspaces[0])
assert state.runtime.can_reconcile
assert not [name for name in sys.modules if name.startswith('chipcompiler.engine')]
"""
    subprocess.run([sys.executable, "-c", code, manifest.project_dir], check=True)


@pytest.mark.parametrize(
    "raw,stored,expected_run",
    [("Ongoing", "Success", "idle"), ("Success", "Ongoing", "orphaned")],
)
def test_projection_does_not_load_lock_or_write(
    tmp_path, root, manifest, monkeypatch, raw, stored, expected_run
):
    markers = EXECUTION if stored == "Ongoing" else {}
    _with_results(
        root, raw, stored, info=EXECUTION if raw == "Ongoing" else {}, run_markers=markers
    )

    def forbidden(*args, **kwargs):
        pytest.fail("read-only projection entered workspace loading or locking")

    monkeypatch.setattr("chipcompiler.data.load_workspace", forbidden)
    monkeypatch.setattr("chipcompiler.utility.workspace_lock.workspace_lock", forbidden)

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    projected = project_workspace_state(manifest, manifest.workspaces[0])
    assert (projected.flow_state, projected.run_state) == (stored.lower(), expected_run)
    assert projected.runtime.can_reconcile is (expected_run == "orphaned")
    expected = json.loads((root / "home" / "flow.json").read_text())
    expected["steps"] = current_flow_document([_step(stored, info=markers)]).get("steps")
    assert read_flow_json(str(root)) == expected
    assert snapshot() == before
    assert not (tmp_path / "ws.lock").exists()


@pytest.mark.parametrize("availability", ["available", "missing", "invalid", "oversized"])
def test_supplied_ledger_never_reopened(root, manifest, monkeypatch, availability):
    if availability != "missing":
        path = _write(root, current_flow_document([]))
        if availability == "invalid":
            path.write_bytes(b"{")
    ledger = read_workspace_flow_ledger(root, max_bytes=1 if availability == "oversized" else 256)
    assert ledger.availability == availability
    assert ledger.strict_valid is (availability == "available")
    monkeypatch.setattr(workspace_state, "read_workspace_flow_ledger", lambda *_: pytest.fail())
    projected = project_workspace_state(manifest, manifest.workspaces[0], ledger=ledger)
    expected = {"available": "not_started", "missing": "missing"}.get(availability, "corrupt")
    assert (projected.status, projected.flow_state, projected.run_state) == (
        expected,
        expected,
        "idle",
    )


def test_missing_workspace_home_or_ledger(root):
    absent = FlowLedgerReadResult("missing", directory_exists=False)
    present = FlowLedgerReadResult("missing", directory_exists=True)
    assert read_workspace_flow_ledger(root) == absent
    root.touch()
    assert read_workspace_flow_ledger(root) == absent
    root.unlink()
    root.mkdir()
    assert read_workspace_flow_ledger(root) == present
    (root / "home").mkdir()
    assert read_workspace_flow_ledger(root) == present
    assert read_flow_json(str(root)) is None


def test_outside_ledger_symlink_blocks_reconcile(tmp_path, root, registered):
    outside = _write(tmp_path / "external", current_flow_document([_step("Ongoing")]))
    home = root / "home"
    home.mkdir(parents=True)
    (home / "flow.json").symlink_to(outside)
    assert read_workspace_flow_ledger(root) == FlowLedgerReadResult(
        "invalid", directory_exists=True
    )
    assert read_flow_json(str(root)) == CORRUPT_FLOW_JSON
    state = project_workspace_state(
        registered, registered.workspaces[0], local_host="host", live_check=lambda _: False
    )
    assert (state.status, state.flow_state) == ("orphaned", "corrupt")
    assert state.runtime.needs_attention and not state.runtime.can_reconcile


def test_external_root_and_contained_symlinks(tmp_path, root, manifest):
    external = tmp_path / "elsewhere" / "workspace"
    external.mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    root.symlink_to(external)
    (external / "facts").mkdir()
    (external / "home").symlink_to("facts")
    (external / "facts" / "flow.json").symlink_to("../ledger.json")
    (external / "ledger.json").write_text(json.dumps(current_flow_document([_step()])))
    entry = replace(manifest.workspaces[0], workspace_path=str(root))
    manifest = replace(manifest, project_dir=str(project), workspaces=(entry,))
    assert project_workspace_state(manifest, entry).status == "success"


@pytest.mark.parametrize(
    "content",
    [b"\xff", b"[", b"[]", b"{}", b'{"schema_version":3,"x":NaN}'],
)
def test_invalid_ledger_is_not_an_empty_run(root, content):
    _write(root, {}).write_bytes(content)
    assert read_workspace_flow_ledger(root) == FlowLedgerReadResult(
        "invalid", directory_exists=True
    )
    assert read_flow_json(str(root)) == CORRUPT_FLOW_JSON


def test_exact_byte_limit_and_oversize_before_parse(root):
    path = _write(root, current_flow_document([_step()]))
    limit = path.stat().st_size
    assert read_workspace_flow_ledger(root, max_bytes=limit).availability == "available"
    oversized = FlowLedgerReadResult("oversized", directory_exists=True)
    assert read_workspace_flow_ledger(root, max_bytes=limit - 1) == oversized
    with path.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    assert read_workspace_flow_ledger(root) == oversized
    assert read_flow_json(str(root)) == CORRUPT_FLOW_JSON


@pytest.mark.parametrize("version", [2, 4, True, "3"])
def test_schema_is_required_even_for_relaxed_reads(root, version):
    _write(root, {**current_flow_document([]), "schema_version": version})
    assert read_workspace_flow_ledger(root, validate_records=False).availability == "invalid"


@pytest.mark.parametrize(
    "steps", [None, {}, [None], [{}], [_step("")], [{**_step(), "name": 1}], [_step(tool=None)]]
)
def test_relaxed_reads_still_check_record_shape(root, steps):
    _write(root, {**current_flow_document([]), "steps": steps})
    assert read_workspace_flow_ledger(root, validate_records=False).availability == "invalid"


def test_relaxed_reads_require_explicit_steps(root):
    document = dict(current_flow_document([]))
    _write(root, document)
    assert read_workspace_flow_ledger(root, validate_records=False).availability == "available"
    del document["steps"]
    _write(root, document)
    assert read_workspace_flow_ledger(root, validate_records=False).availability == "invalid"


def test_record_validation_and_duplicate_rejection_are_independent(root):
    document = current_flow_document([_step(), _step()])
    _write(root, document)
    assert read_workspace_flow_ledger(root).availability == "available"
    assert (
        read_workspace_flow_ledger(
            root, validate_records=False, reject_duplicate_identities=True
        ).availability
        == "invalid"
    )
    document.get("steps", [])[0]["name"] = "unregistered"
    _write(root, document)
    assert read_flow_json(str(root)) == CORRUPT_FLOW_JSON
    relaxed = read_workspace_flow_ledger(
        root, validate_records=False, reject_duplicate_identities=True
    )
    assert relaxed.availability == "available"
    with pytest.raises(ValueError, match="no flow policy registered"):
        ledger_category(relaxed.steps[0])


def test_stale_registration_is_cleared_without_failing_finished_step(
    tmp_path, root, registered, monkeypatch
):
    _with_results(root, "Ongoing", "Success", info=EXECUTION)
    (tmp_path / "project.json").write_text(json.dumps(registered.raw))
    monkeypatch.setattr(runtime_processes, "host_id", lambda: "host")
    monkeypatch.setattr(runtime_processes, "boot_id", lambda: "boot")
    monkeypatch.setattr(process_control, "identity_is_live", lambda _: False)
    state = project_workspace_state(
        registered, registered.workspaces[0], live_check=lambda _: False
    )
    assert (state.flow_state, state.run_state) == ("success", "orphaned")
    assert state.runtime.can_reconcile
    assert process_control.reconcile_process(tmp_path, "ws", RUN_ID, blocking=False) == ()
    updated = load_manifest(str(tmp_path))
    assert updated.raw["runtime_processes"] == {}
    state = project_workspace_state(updated, updated.workspaces[0])
    assert (state.flow_state, state.run_state) == ("success", "idle")


@pytest.mark.parametrize("markers,run_id", [(EXECUTION, RUN_ID), ({}, None)])
def test_ongoing_step_result_is_reconciled(root, manifest, markers, run_id):
    path = _with_results(root, "Success", "Ongoing", run_markers=markers)
    state = project_workspace_state(manifest, manifest.workspaces[0])
    assert (state.flow_state, state.flow.ongoing_steps) == ("ongoing", ("routing",))
    assert state.runtime == RuntimeProcessState(
        "orphaned",
        run_id=run_id,
        orphan_reason="unregistered_ongoing_flow",
        can_reconcile=True,
        reconcile_mode="unregistered",
    )
    assert process_control.reconcile_process(manifest.project_dir, "ws", None, blocking=False) == (
        "routing",
    )
    flow = json.loads((root / "home/flow.json").read_text())
    assert flow["steps"][0]["state"] == json.loads(path.read_text())["state"] == "Incomplete"
    state = project_workspace_state(manifest, manifest.workspaces[0])
    assert (state.flow_state, state.run_state) == ("failed", "idle")


def test_step_projection_keeps_reset_state_and_rejects_partial_generation(root):
    path = _with_results(root, "Unstart", "Success")
    assert read_workspace_flow_ledger(root).raw_flow_status == "unstart"

    stored = json.loads(path.read_text())
    path.write_text(json.dumps({**stored, "state": "Ongoing", "active_generation_id": "orphan"}))
    assert read_workspace_flow_ledger(root).raw_flow_status == "unstart"


def test_step_state_validation_runs_after_replacement(root, registered):
    path = _with_results(root, "Unexpected", "Success")
    state = project_workspace_state(
        registered, registered.workspaces[0], local_host="host", live_check=lambda _: False
    )
    assert (state.flow_state, state.run_state) == ("success", "orphaned")
    assert state.flow.strict_valid and state.runtime.can_reconcile
    path.write_text(json.dumps({**json.loads(path.read_text()), "state": "Unexpected"}))
    assert read_workspace_flow_ledger(root).availability == "invalid"
    relaxed = read_workspace_flow_ledger(root, validate_records=False)
    assert (relaxed.raw_flow_status, relaxed.strict_valid) == ("failed", False)


@pytest.mark.parametrize("bad_state", [None, "", []])
def test_merged_state_must_still_be_a_string_for_relaxed_consumers(root, bad_state):
    _with_results(root, stored=bad_state)
    assert read_workspace_flow_ledger(root, validate_records=False).availability == "invalid"


@pytest.mark.parametrize(
    "kind", ["oversize", "bad_json", "schema_version", "step", "tool", "digest"]
)
def test_unsafe_or_unrelated_step_results_are_ignored(root, kind):
    path = _with_results(root)
    if kind == "oversize":
        path.write_text(path.read_text() + " " * 1024)
    elif kind == "bad_json":
        path.write_bytes(b"\xff")
    elif kind == "digest":
        document = current_flow_document([_step()])
        document[STEP_RESULTS_DIGEST_FIELD] = "mismatch"
        _write(root, document)
    else:
        path.write_text(json.dumps({**json.loads(path.read_text()), kind: "other"}))
    assert read_workspace_flow_ledger(root, max_bytes=1024).raw_flow_status == "success"


@pytest.mark.parametrize(
    ("info", "eligible"),
    [
        ({}, True),
        (None, True),
        ({"runtime_operation": {"operation_id": "job"}}, True),
        ({"execution": {"schema_version": 1, "run_id": ""}}, False),
        ({"execution": {"schema_version": 2, "run_id": RUN_ID}}, False),
        ({"execution": {}, "runtime_operation": {}}, False),
    ],
)
def test_unregistered_ongoing_matches_interrupted_run(root, manifest, info, eligible):
    _write(root, current_flow_document([_step("Ongoing", info=info)]))
    entry = manifest.workspaces[0]
    state = project_workspace_state(manifest, entry)
    assert state.flow.has_recoverable_ongoing is eligible
    expected = RuntimeProcessState(
        "orphaned",
        orphan_reason="unregistered_ongoing_flow",
        can_reconcile=True,
        reconcile_mode="unregistered",
    )
    assert state.runtime == (expected if eligible else RuntimeProcessState("idle"))
    standalone = project_workspace_state(None, entry)
    assert (standalone.status, standalone.runtime) == ("ongoing", RuntimeProcessState("idle"))


def test_pending_only_is_not_an_interrupted_run(root, manifest):
    _write(root, current_flow_document([_step("Pending", info=EXECUTION)]))
    state = project_workspace_state(manifest, manifest.workspaces[0])
    assert state.runtime == RuntimeProcessState("idle")
    assert (state.status, state.flow.pending_steps, state.flow.ongoing_steps) == (
        "ongoing",
        ("routing",),
        (),
    )


def test_counts_and_range_preserve_ledger_order_and_advisory_policy(root, manifest):
    steps = [
        _step("Success", "cts"),
        _step("Pending", "routing"),
        _step("Skipped", "filler"),
        _step("Incomplete", "emir"),
        _step("Invalid", "antenna_check"),
        _step("Invalid", "drc"),
        _step("Incomplete", "lvs"),
        _step("Ongoing", "harden"),
    ]
    _write(root, current_flow_document(steps))
    assert project_workspace_state(manifest, manifest.workspaces[0]).flow == FlowLedgerState(
        "ongoing",
        "available",
        "ongoing",
        directory_exists=True,
        steps_total=8,
        steps_completed=3,
        active_steps=("routing", "harden"),
        pending_steps=("routing",),
        ongoing_steps=("harden",),
        failed_steps=("antenna_check", "drc", "lvs"),
        start_step="cts",
        end_step="harden",
        has_recoverable_ongoing=True,
    )


@pytest.mark.parametrize(
    ("steps", "status", "v1"),
    [
        ([], "unstart", "not_started"),
        ([_step("Unstart")], "unstart", "not_started"),
        ([_step(), _step("Unstart", "filler")], "partial", "in_progress"),
        ([_step("Invalid", "emir")], "failed", "failed"),
        ([_step("Incomplete", "emir"), _step("Skipped")], "success", "success"),
        ([_step("Incomplete")], "failed", "failed"),
        ([_step("Invalid"), _step("Pending", "cts")], "ongoing", "running"),
    ],
)
def test_discovery_and_manifest_aggregation(root, manifest, steps, status, v1):
    document = dict(current_flow_document(steps))
    _write(root, document)
    assert compute_flow_run_status(document) == get_run_status(document) == status
    assert manifest_status_of(document) == v1
    assert project_workspace_state(manifest, manifest.workspaces[0]).flow_state == (
        "ongoing" if v1 == "running" else v1
    )


@pytest.mark.parametrize(
    ("registry", "issue"),
    [
        (None, "runtime_processes registry is invalid"),
        ([], "runtime_processes registry is invalid"),
        ({"ws": None}, "runtime process entry is not a record"),
        ({"ws": "bad"}, "runtime process entry is not a record"),
    ],
)
def test_invalid_registry_never_falls_through_to_unregistered_recovery(
    root, manifest, registry, issue
):
    manifest.raw["runtime_processes"] = registry
    _write(root, current_flow_document([_step("Ongoing")]))
    state = project_workspace_state(manifest, manifest.workspaces[0])
    assert state.status == "orphaned" and state.runtime.needs_attention
    assert state.runtime == RuntimeProcessState("invalid_runtime", issue=issue)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("schema_version", True),
        ("run_id", ""),
        ("run_id", None),
        ("run_id", RUN_ID.upper()),
        ("pid", -1),
        ("workspace_path", "other"),
        ("host_id", None),
    ],
)
def test_invalid_registration_keeps_only_valid_diagnostics(
    root, registered, monkeypatch, field, bad
):
    _write(root, current_flow_document([_step("Ongoing")]))
    registered.raw["runtime_processes"]["ws"][field] = bad
    monkeypatch.setattr("uuid.uuid4", lambda: pytest.fail("generated an inspection UUID"))
    state = project_workspace_state(
        registered, registered.workspaces[0], local_host="host", live_check=lambda _: pytest.fail()
    )
    assert state.runtime.issue
    assert state.runtime == RuntimeProcessState(
        "invalid_runtime",
        run_id=None if field == "run_id" else RUN_ID,
        pid=None if field == "pid" else 42,
        issue=state.runtime.issue,
    )


def test_bad_row_does_not_poison_another_workspace(registered):
    entry = registered.workspaces[0]
    bad = replace(entry, workspace_id="bad", workspace_path=entry.workspace_path + "-bad")
    registered = replace(registered, workspaces=(bad, entry))
    registered.raw["runtime_processes"]["bad"] = {"run_id": RUN_ID}
    rows = [
        project_workspace_state(registered, row, local_host="host", live_check=lambda _: True)
        for row in registered.workspaces
    ]
    assert [(row.run_state, row.status) for row in rows] == [
        ("invalid_runtime", "orphaned"),
        ("running", "running"),
    ]


def test_live_registration_takes_precedence_over_missing_flow_and_archive(registered):
    entry = registered.workspaces[0]
    live = project_workspace_state(registered, entry, local_host="host", live_check=lambda _: True)
    assert (live.status, live.flow_state) == ("running", "missing")
    assert live.runtime.is_live_local and not live.runtime.needs_attention
    assert live.runtime == RuntimeProcessState(
        "running", RUN_ID, 42, "host", 1.0, default_log_path(RUN_ID)
    )
    archived = replace(entry, status="archived")
    frozen = project_workspace_state(
        replace(registered, workspaces=(archived,)),
        archived,
        local_host="host",
        live_check=lambda _: True,
    )
    assert frozen == replace(live, archived=True, status="archived")


def test_option_like_workspace_id_blocks_reconcile(root, manifest):
    _write(root, current_flow_document([_step("Ongoing")]))
    entry = replace(manifest.workspaces[0], workspace_id="-flag")
    manifest = replace(manifest, workspaces=(entry,))
    assert project_workspace_state(manifest, entry).runtime == RuntimeProcessState(
        "orphaned", orphan_reason="unregistered_ongoing_flow"
    )


@pytest.mark.parametrize("availability", ["missing", "invalid", "oversized"])
def test_stale_local_registration_allows_missing_but_not_bad_ledger(root, registered, availability):
    (root / "home").mkdir(parents=True)
    if availability == "invalid":
        (root / "home" / "flow.json").write_bytes(b"{")
    elif availability == "oversized":
        _write(root, current_flow_document([]))
    ledger = read_workspace_flow_ledger(root, max_bytes=1 if availability == "oversized" else 256)
    assert ledger.availability == availability
    state = project_workspace_state(
        registered,
        registered.workspaces[0],
        ledger=ledger,
        local_host="host",
        live_check=lambda _: False,
    )
    assert state.run_state == "orphaned"
    assert state.runtime.can_reconcile is (availability == "missing")


def test_stale_local_registration_needs_safe_target_before_reconcile(root, registered):
    entry = registered.workspaces[0]

    def inspect():
        return project_workspace_state(
            registered, entry, local_host="host", live_check=lambda _: False
        ).runtime

    missing = inspect()
    assert missing == RuntimeProcessState(
        "orphaned",
        RUN_ID,
        42,
        "host",
        1.0,
        default_log_path(RUN_ID),
        orphan_reason="stale_local_process",
    )
    assert missing.needs_attention
    recoverable = replace(
        missing, can_reconcile=True, reconcile_mode="registered", reconcile_run_id=RUN_ID
    )
    _write(root, current_flow_document([_step("Pending")]))
    assert inspect() == recoverable
    _write(root, current_flow_document([_step("Ongoing", info=EXECUTION)]))
    assert inspect() == recoverable


def test_remote_never_probes_local_pid_or_offers_reconcile(registered, root):
    _write(root, current_flow_document([_step("Ongoing")]))
    state = project_workspace_state(
        registered, registered.workspaces[0], local_host="other", live_check=lambda _: pytest.fail()
    )
    assert state.status == "running"
    assert state.runtime == RuntimeProcessState(
        "running_remote", RUN_ID, 42, "host", 1.0, default_log_path(RUN_ID)
    )


@pytest.mark.parametrize("probe", ["host_id", "boot_id"])
def test_unavailable_identity_is_not_evidence_of_death(registered, root, monkeypatch, probe):
    _write(root, current_flow_document([_step("Ongoing")]))

    def unavailable(*args):
        if probe == "boot_id":
            raise RuntimeProcessError("unavailable", "probe failed")
        raise OSError("probe failed")

    monkeypatch.setattr(runtime_processes, "host_id", lambda: "host")
    monkeypatch.setattr(runtime_processes, probe, unavailable)
    state = project_workspace_state(registered, registered.workspaces[0])
    assert state.runtime == RuntimeProcessState(
        "running_remote", RUN_ID, 42, "host", 1.0, default_log_path(RUN_ID), issue="probe failed"
    )
