import json
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.flow.topology import build_flow_topology
from chipcompiler.data.handshake import load_response
from chipcompiler.data.step.results import results_digest
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.project.runtime_processes import default_log_path, require_unused_run_id
from chipcompiler.storage.artifacts.handshake import write_response
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.storage.artifacts.response import build_step_response
from chipcompiler.storage.generation.store import GenerationStore
from test.flow_fixture import publish_response


def test_derive_rewrites_workspace_paths_without_corrupting_frozen_replay(tmp_path):
    from chipcompiler.engine.workspace.paths import (
        replace_path_prefix,
        rewrite_workspace_json_paths,
    )

    source, target = str(tmp_path / "source"), str(tmp_path / "target")
    staging = tmp_path / "staging"
    home = staging / "home"
    home.mkdir(parents=True)
    config = home / "flow.json"
    config.write_text(json.dumps({"input": source + "/origin/top.v"}))
    recording = staging / "placement_placeopt/output/geometry/replay/attempts/a"
    recording.mkdir(parents=True)
    evidence = recording / "logical.json"
    original = json.dumps({"source": source + "/origin/top.v", "modules": {}}).encode()
    evidence.write_bytes(original)
    digest = sha256(original).hexdigest()
    manifest = recording / "manifest.json"
    manifest.write_text(json.dumps({"files": {"logical.json": {"sha256": digest}}}))
    manifest_bytes = manifest.read_bytes()

    rewrite_workspace_json_paths(staging, lambda value: replace_path_prefix(value, source, target))

    assert json.loads(config.read_text()) == {"input": target + "/origin/top.v"}
    assert evidence.read_bytes() == original
    assert sha256(evidence.read_bytes()).hexdigest() == digest
    assert manifest.read_bytes() == manifest_bytes


def test_derive_rejects_existing_target(tmp_path):
    source = tmp_path / "source"
    (source / "home").mkdir(parents=True)
    (source / "home" / "engineering-snapshot.json").write_text("{}", encoding="utf-8")

    with pytest.raises(WorkspaceLifecycleError) as excinfo:
        derive_workspace(source, tmp_path)

    assert excinfo.value.code == "workspace_exists"


def test_derive_rejects_source_without_engineering_snapshot(tmp_path):
    source = tmp_path / "source"
    (source / "home").mkdir(parents=True)

    with pytest.raises(WorkspaceLifecycleError) as excinfo:
        derive_workspace(source, tmp_path / "target")

    assert excinfo.value.code == "workspace_invalid"


def test_derive_rejects_empty_flow(tmp_path):
    source = tmp_path / "source"
    (source / "home").mkdir(parents=True)
    (source / "home/engineering-snapshot.json").write_text("{}")
    (source / "home/flow.json").write_text('{"schema_version": 3, "steps": []}')

    with pytest.raises(WorkspaceLifecycleError, match="no flow steps") as excinfo:
        derive_workspace(source, tmp_path / "target")
    assert excinfo.value.code == "workspace_invalid"


def test_derive_rejects_target_inside_source(tmp_path):
    source = tmp_path / "source"
    (source / "home").mkdir(parents=True)
    (source / "home" / "engineering-snapshot.json").write_text("{}", encoding="utf-8")

    with pytest.raises(WorkspaceLifecycleError) as excinfo:
        derive_workspace(source, source / "nested" / "target")

    assert excinfo.value.code == "workspace_invalid"
    assert not (source / "nested").exists()


def test_derive_no_wait_leaves_no_target_lock_when_source_busy(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    # "child" sorts before "probe", so a sorted acquisition would create the
    # target lock file before discovering the busy source lock.
    source = tmp_path / "probe"
    (source / "home").mkdir(parents=True)
    (source / "home" / "engineering-snapshot.json").write_text("{}", encoding="utf-8")
    target = tmp_path / "child"

    with (tmp_path / "probe.lock").open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            derive_workspace(source, target, blocking=False)

    assert not (tmp_path / "child.lock").exists()
    assert not target.exists()


@pytest.fixture
def source_workspace(tmp_path, minimal_ics55_pdk_factory):
    fixture = Path(__file__).parents[1] / "fixtures" / "workspace_spec" / "valid.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    bindings = payload["workspaceBindings"]
    bindings["inputs"] = {
        key: str(fixture.parent / value) for key, value in bindings["inputs"].items()
    }
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    return create_workspace_from_spec(tmp_path / "source", payload["workspaceSpec"], bindings)


def test_full_reset_never_copies_step_artifacts(tmp_path, source_workspace, monkeypatch):
    import chipcompiler.engine.workspace.derive as derive

    source = source_workspace.directory
    build_flow_for_workspace(source_workspace)
    folders = ("output", "data", "feature", "analysis", "report", "log")
    artifacts = [
        Path(record["directory"]) / folder
        for record in source_workspace.flow.steps()
        for folder in folders
    ]
    for relative in artifacts:
        (source / relative).mkdir(exist_ok=True)
        (source / relative / "historical").write_text("old result")
    copy_tree = derive.copy_workspace_tree
    copied = []

    def inspect_staging(root, staging, **kwargs):
        copy_tree(root, staging, **kwargs)
        # Inspect before prepare_workspace_for_rerun can delete any evidence.
        copied.append([path for path in artifacts if (staging / path).exists()])

    monkeypatch.setattr(derive, "copy_workspace_tree", inspect_staging)
    derive_workspace(source, tmp_path / "reset")
    assert copied == [[]]


def test_derive_plans_from_ledger_after_lock_acquisition(tmp_path, source_workspace, monkeypatch):
    import chipcompiler.utility.workspace_lock as locks

    source = source_workspace.directory
    target = tmp_path / "branch"
    flow = build_flow_for_workspace(source_workspace)
    rcx = source_workspace.flow.get_step("rcx")
    artifact = Path(rcx["directory"]) / "output/corner.spef"
    lock = locks.workspace_lock

    @contextmanager
    def finish_rcx_before_lock(path, **kwargs):
        if path == source:
            (source / artifact).write_text("*SPEF")
            rcx["state"] = "Success"
            publish_response(source, rcx["directory"])
            assert flow.save()
        with lock(path, **kwargs):
            yield

    monkeypatch.setattr(locks, "workspace_lock", finish_rcx_before_lock)
    derive_workspace(source, target, reset_from_step="sta")
    assert (target / artifact).samefile(source / artifact)


def test_derive_sweeps_stale_staging_siblings(tmp_path, source_workspace):
    source = source_workspace.directory
    stale = tmp_path / ".branch.staging-crashed"
    sealed = stale / "step/.generations/step-attempt-old"
    sealed.mkdir(parents=True)
    artifact = source / "artifact.v"
    artifact.write_bytes(b"sealed output")
    artifact.chmod(0o444)
    (sealed / artifact.name).hardlink_to(artifact)
    sealed.chmod(0o555)
    Path(f"{stale}.lock").write_text("", encoding="utf-8")
    target = tmp_path / "branch"

    derived = derive_workspace(source, target)

    assert derived is not None
    assert target.is_dir()
    assert not stale.exists()
    assert not Path(f"{stale}.lock").exists()
    assert (artifact.read_bytes(), stat.S_IMODE(artifact.stat().st_mode)) == (
        b"sealed output",
        0o444,
    )


def test_derived_workspace_starts_with_its_own_run_history(tmp_path, source_workspace):
    source = source_workspace.directory
    run_id, interrupted_id = str(uuid4()), str(uuid4())
    history = [
        Path(default_log_path(run_id)),
        Path("log") / f"{run_id}.run.json",
        Path(default_log_path(interrupted_id)),
    ]
    for path in history:
        (source / path).write_text("source run", encoding="utf-8")

    target = tmp_path / "derived"
    derive_workspace(source, target)

    assert all((source / path).is_file() for path in history)
    assert not any((target / path).exists() for path in history)
    require_unused_run_id(target, run_id)
    require_unused_run_id(target, interrupted_id)


@pytest.mark.parametrize("location", ["record", "info"])
def test_derive_preserves_explicit_inputs_and_topology(tmp_path, source_workspace, location):
    source, target = source_workspace.directory, tmp_path / "branch"
    flow = build_flow_for_workspace(source_workspace)
    records = {record["name"]: record for record in source_workspace.flow.steps()}
    rcx = records["rcx"]
    declaration = rcx if location == "record" else rcx["info"]
    declaration["input_step"] = "routing"
    for name, key, filename in (
        ("post_route_lec", "golden_verilog", "golden.v"),
        ("sta", "spef", "gcd.spef"),
    ):
        path = source / "origin" / filename
        path.write_text(filename)
        records[name]["info"][key] = str(path)
    assert flow.save()
    before = (source / "home/flow.json").read_bytes()

    branch = derive_workspace(source, target, reset_from_step="post_route_lec")

    ledger = load_flow_document(target / "home/flow.json")
    assert "steps" in ledger and "topology" in ledger
    assert ledger["topology"] == build_flow_topology(ledger["steps"])
    assert ledger["topology"]["steps"]["rcx"]["design_source"] == "routing"
    assert branch.design.golden_verilog == target / "origin/golden.v"
    assert branch.flow.get_step("sta")["info"]["spef"] == str(target / "origin/gcd.spef")
    assert (source / "home/flow.json").read_bytes() == before


def test_derive_retains_only_upstream_tool_notices_and_clears_failed_attempt(
    tmp_path, source_workspace
):
    source, target = source_workspace.directory, tmp_path / "branch"
    flow = build_flow_for_workspace(source_workspace)
    records = {step["name"]: step for step in source_workspace.flow.steps()}
    for name in ("placement", "cts"):
        records[name].update(
            state="Success",
            notices=[
                {"code": "place.target_density_ignored", "message": f"{name} used utilization"}
            ],
        )
    records["routing"].update(
        state="Incomplete",
        failure={"kind": "tool_error", "message": "routing failed", "summary": "routing failed"},
    )
    assert flow.save()

    derive_workspace(source, target, reset_from_step="cts")

    ledger = load_flow_document(target / "home/flow.json")
    assert "steps" in ledger
    copied = {step["name"]: step for step in ledger["steps"]}
    assert copied["placement"] == records["placement"]
    assert "notices" not in copied["cts"]
    assert "failure" not in copied["routing"]


@pytest.mark.parametrize("start", ["rcx", ""])
def test_derive_discards_only_invalidated_run_results(tmp_path, source_workspace, start):
    source, target = source_workspace.directory, tmp_path / "branch"
    flow = build_flow_for_workspace(source_workspace)
    records = {record["name"]: record for record in source_workspace.flow.steps()}
    for name in ("routing", "rcx", "sta"):
        record = records[name]
        record.update(
            {
                "state": "Success",
                "runtime": "0:1:2",
                "peak memory (mb)": 42,
                "resource_observation": {"attempt_id": "old"},
                "checklist": [{"step": name}],
                "checklist_status": {"status": "passed", "blocked": False},
                "checklist_waiver": {"reason": "old"},
            }
        )
        publish_response(source, record["directory"])
        (source / record["directory"] / "output/result").write_text(name)
        for folder in ("output", "data", "feature", "analysis", "report", "log"):
            directory = source / record["directory"] / folder
            directory.mkdir(exist_ok=True)
            (directory / "artifact").write_text(name)
        (source / record["directory"] / "control.txt").write_text(name)
    (source / "home/qor_report.json").write_text('{"feasibility":{"status":"PASS"}}')
    records["sta"]["info"].update({"execution": {"started_at": 1}, "runtime_operation": {}})
    assert flow.save()
    before = {
        path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()
    }

    derive_workspace(source, target, reset_from_step=start)
    assert not (target / "home/qor_report.json").exists()

    ledger = load_flow_document(target / "home/flow.json")
    assert "steps" in ledger
    assert ledger.get("step_results_digest") == results_digest(ledger["steps"])
    assert read_engineering_snapshot_from_directory(target)["flow"] == ledger
    copied = {step["name"]: step for step in ledger["steps"]}
    for name in ("routing", "rcx", "sta"):
        step = copied[name]
        directory = target / step["directory"]
        if start:
            assert (directory / "control.txt").read_text() == name
            assert len(list(directory.glob("*/artifact"))) == (6 if name == "routing" else 0)
        if start and name == "routing":
            assert step == records[name]
            assert load_response(directory) == load_response(source / step["directory"])
            assert (directory / "output/result").read_text() == name
            continue
        assert step == flow.init_flow_step(name, step["tool"], "Unstart") | {
            "directory": records[name]["directory"]
        }
        assert load_response(directory) is None
        assert not (directory / "output/result").exists()
    assert {
        path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()
    } == before


def test_derive_keeps_upstream_subflow_and_relocated_checklist(tmp_path, source_workspace):
    source, target = source_workspace.directory, tmp_path / "source-fork"
    flow = build_flow_for_workspace(source_workspace)
    synthesis = source_workspace.flow.get_step("synthesis")
    folder = Path(synthesis["directory"])
    subflow = json.loads((source / folder / "subflow.json").read_text())
    subflow["steps"][0]["state"] = "Success"
    (source / folder / "subflow.json").write_text(json.dumps(subflow))
    checklist = folder / "checklist.json"
    before = (source / checklist).read_bytes()
    synthesis["state"] = "Success"
    synthesis["checklist_status"] = {"status": "passed", "source": str(source / checklist)}
    assert flow.save()
    (source / folder).chmod(0o555)

    derive_workspace(source, target, reset_from_step="pre_floorplan")

    ledger = load_flow_document(target / "home/flow.json")
    assert "steps" in ledger
    assert ledger["steps"][0].get("checklist_status") == {
        "status": "passed",
        "source": str(target / checklist),
    }
    assert ledger.get("step_results_digest") == results_digest(ledger["steps"])
    assert read_engineering_snapshot_from_directory(target)["flow"] == ledger
    assert (target / checklist).read_bytes() == before
    assert json.loads((target / folder / "subflow.json").read_text())["steps"] == subflow["steps"]
    assert stat.S_IMODE((source / folder).stat().st_mode) == 0o555
    assert (target / folder).stat().st_mode & stat.S_IWUSR


@pytest.mark.parametrize("start", ["pre_floorplan", ""])
def test_derive_preserves_sealed_generations_only_for_retained_steps(
    tmp_path, source_workspace, start
):
    source, target = source_workspace.directory, tmp_path / "branch"
    flow = build_flow_for_workspace(source_workspace)
    attempt_id = "step-attempt-test"
    steps = source_workspace.flow.steps()[:2]
    originals = {}
    for step in steps:
        directory = source / step["directory"]
        store = GenerationStore(directory, step["name"])
        attempt = store.prepare_staging(attempt_id)
        built = flow.get_workspace_step(step["name"])
        assert built is not None
        request = build_step_request(
            source, steps, built, attempt_id=attempt_id, layout_image=False
        )
        write_response(
            attempt, build_step_response(request, built, succeeded=True, declared_spef=None)
        )
        (attempt / "subflow.json").write_text(json.dumps({"path": str(directory / "subflow.json")}))
        (attempt / "commit-pointer.json").write_text(json.dumps({"attempt_id": attempt_id}))
        (attempt / "netlist.v").write_bytes(b"module top; endmodule\n")
        committed = store.commit_generation(attempt_id)
        generation = committed.generation_dir
        pointer = directory / "commit-pointer.json"
        pointer.write_bytes((generation / pointer.name).read_bytes())
        pointer.chmod(0o444)
        (store.prepare_staging("step-attempt-incomplete") / "partial").touch()
        step.update(
            state="Success",
            active_generation_id=attempt_id,
            manifest_sha256=committed.head.manifest_sha256,
        )
        for path in (generation, *generation.iterdir(), store.head_path, pointer):
            originals[path.relative_to(source)] = (
                path.read_bytes() if path.is_file() else None,
                path.stat(),
            )
    assert flow.save()

    derived = derive_workspace(source, target, reset_from_step=start)

    for index, step in enumerate(steps):
        keep = bool(start and index == 0)
        assert derived.flow.get_step(step["name"])["state"] == ("Success" if keep else "Unstart")
        directory = target / step["directory"]
        assert (directory / ".generations").exists() == keep
        assert (directory / "commit-pointer.json").exists() == keep
        assert not (directory / ".staging").exists()
    for path, (content, before) in originals.items():
        original = source / path
        after = original.stat()
        assert (after.st_mode, after.st_ino, after.st_mtime_ns) == (
            before.st_mode,
            before.st_ino,
            before.st_mtime_ns,
        )
        if content is not None:
            assert original.read_bytes() == content
        copy = target / path
        assert copy.exists() == bool(start and path.is_relative_to(steps[0]["directory"]))
        if copy.exists():
            from chipcompiler.utility.file import ensure_user_rw_mode

            assert stat.S_IMODE(copy.stat().st_mode) == ensure_user_rw_mode(
                before.st_mode, is_dir=copy.is_dir()
            )
            payload = attempt_id in path.parts and path.name != "artifact-manifest.v1.json"
            assert copy.samefile(original) == (content is not None and payload)
            if content is not None:
                assert copy.read_bytes() == content
                if not payload:
                    assert copy.stat().st_nlink == 1


@pytest.mark.parametrize(
    "claim", ["duplicate", "duplicate-name", "symlink", "origin", "defview", "Config", "../outside"]
)
def test_derive_rejects_unsafe_step_directory_claims(tmp_path, source_workspace, claim):
    source, target = source_workspace.directory, tmp_path / "branch"
    path = source / "home/flow.json"
    ledger = json.loads(path.read_text())
    upstream, reset = ledger["steps"][:2]
    upstream_dir = source / upstream["directory"]
    upstream_dir.mkdir(exist_ok=True)
    if claim == "duplicate-name":
        reset["name"] = upstream["name"]
    elif claim == "symlink":
        reset["directory"] = "alias"
        (source / "alias").symlink_to(upstream_dir)
    else:
        reset["directory"] = upstream["directory"] if claim == "duplicate" else claim
    path.write_text(json.dumps(ledger))
    before = path.read_bytes()

    with pytest.raises((WorkspaceLifecycleError, ValueError)):
        derive_workspace(source, target, reset_from_step=reset["name"])

    assert path.read_bytes() == before
    assert not target.exists()


def test_derive_and_rerun_reset_drop_stale_replay_view_cache(tmp_path, source_workspace):
    from chipcompiler.data import prepare_workspace_for_rerun
    from chipcompiler.engine.workspace.reset import prepare_steps_for_rerun

    source = source_workspace.directory
    source_replay = source / "home" / "replay-view.json"
    source_replay.write_text('{"schema":"ecos.replay.catalog.v1","steps":[]}', encoding="utf-8")

    # 1. derive_workspace omits source's GUI replay-view.json while leaving source untouched.
    target = tmp_path / "forked"
    derived = derive_workspace(source, target, reset_from_step="synthesis")
    assert source_replay.is_file()
    assert not (target / "home" / "replay-view.json").exists()

    # 2. Step suffix rerun invalidates a cached replay-view.json.
    target_replay = target / "home" / "replay-view.json"
    target_replay.write_text('{"stale":true}', encoding="utf-8")
    flow = build_flow_for_workspace(derived, create_step_workspaces=False)
    flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
    prepare_steps_for_rerun(derived, flow, flow.workspace_steps[:1])
    assert not target_replay.exists()

    # 3. Full workspace rerun reset also invalidates replay-view.json.
    target_replay.write_text('{"stale":true}', encoding="utf-8")
    prepare_workspace_for_rerun(derived, flow, preserve_user_inputs=True)
    assert not target_replay.exists()
