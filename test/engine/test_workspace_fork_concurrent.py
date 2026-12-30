"""A live run may lend only its completed prefix, under pins and two fences."""

import json
import subprocess
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from uuid import uuid4

import pytest

from chipcompiler.data.handshake import DesignFiles
from chipcompiler.data.workspace.transaction import WorkspaceFileTransaction
from chipcompiler.engine.workspace import derive, source_snapshot
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.project import runtime_processes
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility.workspace_lock import owns_workspace_lock
from test.cli.project import test_managed_workspace_fork_cli
from test.cli.project.test_workspace_fork_plan import _fork, _step
from test.engine import test_workspace_derive as fixtures
from test.engine.test_workspace_fork_lec import _commit

source_workspace = fixtures.source_workspace
completed_source = test_managed_workspace_fork_cli.completed_source


@contextmanager
def _held(*paths):
    # Use independent open file descriptions, not inherited reentrant thread state.
    script = """
import fcntl, select, sys
locks = [open(path, 'a') for path in sys.argv[1:]]
for lock in locks:
    fcntl.flock(lock, fcntl.LOCK_EX)
print('ready', flush=True)
if not select.select([sys.stdin], [], [], 20)[0]:
    sys.exit('fork waited for a busy source lock')
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, *paths],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        text=True,
    ) as proc:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "ready"
        try:
            yield proc.pid
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0


@pytest.fixture
def running(source_workspace):
    build_flow_for_workspace(source_workspace)
    output = _step(source_workspace, "cts").output
    output.verilog.write_bytes(b"module gcd; endmodule")
    output.def_.write_bytes(b"VERSION 5.8 ;")
    link = _commit(
        source_workspace, "cts", design=DesignFiles(verilog=output.verilog, def_=output.def_)
    )
    for row in source_workspace.flow.steps():
        row["state"] = {"harden": "Ongoing", "pre_floorplan": "Skipped"}.get(row["name"], "Success")
    source_workspace.flow.data["run_id"] = "active-run"
    assert save_ledger(source_workspace.flow)
    return source_workspace.directory, link


@pytest.mark.parametrize("blocking", [False, True])
@pytest.mark.parametrize("bounded", [False, True])
def test_busy_downstream_forks_verified_prefix(running, tmp_path, monkeypatch, blocking, bounded):
    source, link = running
    target = tmp_path / "child"
    store = GenerationStore(source / link.step_directory, "cts")
    copy = derive.copy_workspace_tree
    prepare = derive._prepare_derived_flow
    assert link.attempt_id is not None
    attempt = link.attempt_id

    def copying(root, staging, **kwargs):
        assert store.pin_registry.active_pin_count(attempt) == 1
        copy(root, staging, **kwargs)
        # Simulate copytree racing a downstream ledger publication. Hydration
        # must never rely on the document read by copytree.
        (staging / "home/flow.json").write_text("{}")

    def preparing(*args, **kwargs):
        assert store.pin_registry.active_pin_count(attempt) == 1
        return prepare(*args, **kwargs)

    monkeypatch.setattr(derive, "copy_workspace_tree", copying)
    monkeypatch.setattr(derive, "_prepare_derived_flow", preparing)
    with _held(source.with_suffix(".lock")):
        child = derive.derive_workspace(
            source,
            target,
            reset_from_step="routing",
            through_step="harden",
            bounded=bounded,
            blocking=blocking,
        )
    assert store.pin_registry.active_pin_count(attempt) == 0
    assert "run_id" not in child.flow.data
    assert child.flow.get_step("harden")["state"] == "Unstart"
    assert child.flow.get_step("routing")["state"] == "Unstart"
    if not bounded:
        assert child.flow.get_step("cts")["state"] == "Success"
        assert child.flow.get_step("pre_floorplan")["state"] == "Skipped"
    assert json.loads((source / "home/flow.json").read_text())["run_id"] == "active-run"


def _refuse(source, target, *locks):
    with _held(source.with_suffix(".lock"), *locks), pytest.raises(BlockingIOError):
        derive.derive_workspace(source, target, reset_from_step="routing", blocking=False)
    assert not target.exists()
    assert not target.with_suffix(".lock").exists()


def test_managed_snapshot_requires_matching_live_run(completed_source):
    project, source, _ = completed_source
    workspace = load_workspace(source)
    run_id = str(uuid4())
    workspace.flow.data["run_id"] = run_id
    workspace.flow.get_step("harden")["state"] = "Ongoing"
    assert save_ledger(workspace.flow)
    with _held(source.with_suffix(".lock")) as pid:
        identity = replace(
            runtime_processes.current_process_identity(),
            pid=pid,
            pgid=pid,
            process_start_id=runtime_processes._process_start_id(pid),
        )
        entry = runtime_processes.build_runtime_entry(
            project,
            source,
            run_id=run_id,
            runtime_id="fork-run",
            log_path=runtime_processes.default_log_path(run_id),
            identity=identity,
        )
        runtime_processes.register_runtime_process(project, "source", entry)
        plan = _fork(project, "source", "child", "--from", "routing", "--no-wait")
        assert plan["mode"] == "continuation"
    # The next lock holder is not the registered process.
    _refuse(source, project / "orphan")


@pytest.mark.parametrize("busy", ["placement", "routing", "none"])
def test_requires_strictly_downstream_activity(running, source_workspace, tmp_path, busy):
    source, _ = running
    if busy == "none":
        source_workspace.flow.get_step("harden")["state"] = "Success"
    else:
        source_workspace.flow.get_step(busy)["state"] = "Ongoing"
    assert save_ledger(source_workspace.flow)
    _refuse(source, tmp_path / "child")


@pytest.mark.parametrize("lock", ["ledger", "generation"])
def test_no_wait_on_contended_storage_lock(running, tmp_path, lock):
    source, link = running
    path = ".flow.lock" if lock == "ledger" else f".step_locks/{link.step_directory}.lock"
    _refuse(source, tmp_path / "child", source / "home" / path)


def test_malformed_runtime_entry_refuses_snapshot(completed_source):
    project, source, _ = completed_source
    workspace = load_workspace(source)
    workspace.flow.get_step("harden")["state"] = "Ongoing"
    assert save_ledger(workspace.flow)
    manifest = project / "project.json"
    data = json.loads(manifest.read_text())
    data["runtime_processes"] = {"source": {"pid": 1}}
    manifest.write_text(json.dumps(data))
    _refuse(source, project / "child")


def test_no_wait_releases_pin_on_contended_preflight(running, tmp_path, monkeypatch):
    source, link = running
    store = GenerationStore(source / link.step_directory, "cts")
    assert link.attempt_id is not None
    attempt = link.attempt_id
    pin = source_snapshot._pin_prefix
    step_lock = source / "home/.step_locks" / f"{link.step_directory}.lock"
    with ExitStack() as holders:

        def pin_then_contend(*args, **kwargs):
            pinned = pin(*args, **kwargs)
            assert store.pin_registry.active_pin_count(attempt) == 1
            # The ledger fence fails and pin cleanup must not wait for the store lock.
            holders.enter_context(_held(source / "home/.flow.lock", step_lock))
            return pinned

        monkeypatch.setattr(source_snapshot, "_pin_prefix", pin_then_contend)
        _refuse(source, tmp_path / "child")
    assert store.pin_registry.active_pin_count(attempt) == 0


@pytest.mark.parametrize("before_publish", [True, False])
def test_configuration_check_finishes_before_registration(
    running, tmp_path, monkeypatch, before_publish
):
    source, link = running
    target = tmp_path / "child"
    config_lock = source.parent / f".{source.name}.configuration.lock"
    config_lock.unlink(missing_ok=True)
    store = GenerationStore(source / link.step_directory, "cts")
    read = source_snapshot.read_workspace_file_transaction
    registered = []

    @contextmanager
    def reading(root):
        with read(root):
            yield
            # Race the transaction's exit check, after the last explicit fence.
            assert owns_workspace_lock(target)
            assert not target.exists()
            if before_publish:
                config_lock.touch()

    def commit(publish):
        with publish() as child:
            assert owns_workspace_lock(target)
            assert link.attempt_id is not None
            assert store.pin_registry.active_pin_count(link.attempt_id) == 0
            registered.append(child.directory)
            config_lock.touch()
            return child

    monkeypatch.setattr(source_snapshot, "read_workspace_file_transaction", reading)
    expected = pytest.raises(BlockingIOError) if before_publish else nullcontext()
    with _held(source.with_suffix(".lock")), expected:
        derive.derive_workspace(
            source, target, reset_from_step="routing", blocking=False, commit_workspace=commit
        )
    assert target.exists() is not before_publish
    assert registered == ([] if before_publish else [target])
    assert config_lock.exists()
    assert not list(tmp_path.glob(".child.staging-*"))


def test_config_transaction_refuses_snapshot(running, tmp_path):
    source, _ = running
    with WorkspaceFileTransaction.begin(source, [source / "home/params.toml"]):
        _refuse(source, tmp_path / "child")


@pytest.mark.parametrize("sibling", [".source.staging-refresh", ".ecc-delete-source-pending"])
def test_pending_lifecycle_change_refuses_snapshot(running, tmp_path, sibling):
    source, _ = running
    (tmp_path / sibling).mkdir()
    _refuse(source, tmp_path / "child")


@pytest.mark.parametrize("when", ["copy", "publish", "head"])
def test_snapshot_change_aborts_and_releases_pins(running, tmp_path, monkeypatch, when):
    source, link = running
    store = GenerationStore(source / link.step_directory, "cts")
    target = tmp_path / "child"
    hook = "create_engineering_snapshot" if when == "publish" else "copy_workspace_tree"
    original = getattr(derive, hook)

    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        if when == "head":
            (store.prepare_staging("changed") / "new").touch()
            store.commit_generation("changed")
        else:
            path = source / "home/flow.json"
            doc = json.loads(path.read_text())
            doc["steps"][0]["state"] = "Ongoing"
            path.write_text(json.dumps(doc))
        return result

    monkeypatch.setattr(derive, hook, change)
    with _held(source.with_suffix(".lock")), pytest.raises(BlockingIOError):
        derive.derive_workspace(source, target, reset_from_step="routing", blocking=False)
    assert not target.exists()
    assert not list(tmp_path.glob(".child.staging-*"))
    assert link.attempt_id is not None
    assert store.pin_registry.active_pin_count(link.attempt_id) == 0
