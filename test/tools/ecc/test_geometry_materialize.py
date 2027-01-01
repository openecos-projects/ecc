"""Exercise the workspace lock and publication boundary with a fake native exporter."""

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.artifacts.geometry import CLOCK_TREE_FILENAMES
from chipcompiler.data.handshake import StepInputs, StepRequest, write_request
from chipcompiler.engine.workspace import geometry_materialize as materialize
from chipcompiler.engine.workspace.edit import worker
from chipcompiler.engine.workspace.geometry_materialize import materialize_step_geometry
from chipcompiler.tools import geometry_display
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.runner import _save_geometry_snapshot
from chipcompiler.tools.ecc_placeopt import artifacts
from chipcompiler.tools.geometry import (
    CLOCK_TREE_FILES,
    read_headless,
    read_manifest,
    validate_manifest,
)
from chipcompiler.utility.workspace_lock import workspace_lock
from test.flow_fixture import current_flow_document
from test.geometry_fixture import write_manifest
from test.tools.test_geometry_display import asset


@pytest.fixture
def native(monkeypatch):
    module = Mock()
    monkeypatch.setattr(worker, "ECCToolsModule", lambda: module)
    monkeypatch.setattr(worker, "run_worker", worker.execute)

    def export(output_dir, schema_version, thumbnail_path, clock_tree_stage, clock_tree_graph):
        assert thumbnail_path is None
        assert output_dir.name.startswith(".materialize-staging-")
        epoch = module.geometry_snapshot_save.call_count
        manifest = write_manifest(output_dir, schema_version, epoch=epoch)
        if clock_tree_stage:
            with manifest.open("a") as stream:
                for key in CLOCK_TREE_FILES:
                    path = f"epochs/{epoch}/{key}.bin"
                    (output_dir / path).write_bytes(b"tree")
                    stream.write(f"{key}={path}\n")
        return True

    module.geometry_snapshot_save.side_effect = export
    module.ecc.export_geometry_drc_display.side_effect = lambda path: asset(
        Path(path), kind="drc", key="drc", records=True
    )
    return module


def _step(root, name, monkeypatch):
    workspace = Workspace(
        directory=root, design=OriginDesign(name="chip"), config={"db": root / "db.json"}
    )
    workspace.parameters.data["geometry"] = {"mode": "lazy", "clock_tree": True}
    monkeypatch.setattr(materialize, "load_workspace", lambda *args, **kwargs: workspace)
    step = build_step(workspace, name, None, None)
    build_step_space(step)
    flow = current_flow_document([{"name": name, "tool": "ecc", "state": "Success"}])
    (root / "home").mkdir()
    (root / "home/flow.json").write_text(json.dumps(flow))
    assert step.output.def_ and step.output.dir
    step.output.def_.write_bytes(b"design")
    (step.output.dir / "a.pre_edit.def.gz").write_bytes(b"stale")
    return workspace, step


def test_drc_display_survives_cleanup_and_publishes_once(tmp_path, native, monkeypatch):
    workspace, step = _step(tmp_path, "drc", monkeypatch)
    assert step.directory is not None
    assert step.output.dir is not None
    assert step.output.geometry is not None
    assert step.output.geometry_manifest is not None
    step_dir = step.directory
    output_dir = step.output.dir
    geometry = step.output.geometry
    manifest = step.output.geometry_manifest
    write_request(
        StepRequest(
            workspace_directory=tmp_path,
            step=step.name,
            tool=step.tool,
            step_directory=step_dir.name,
            attempt_id="current",
            inputs=StepInputs(),
            design_source=None,
            upstream={},
            final_step=False,
            layout_image=True,
        )
    )
    started = geometry_display.begin(step)
    assert _save_geometry_snapshot(workspace, step, native)
    original = step_dir / "data/sta.gdisplay"
    info = asset(original, kind="sta")
    assert geometry_display.publish(step, started)
    shutil.rmtree(step_dir / "data")
    sidecars = output_dir / "geometry_sidecars/current"
    assert geometry_display.metadata(sidecars / "display/0000.gdisplay") == info
    for name in ("replay", "power"):
        (geometry / name).mkdir()
        (geometry / name / "keep").touch()
    published = []
    replace = Path.replace

    def observe(path, target):
        if target == manifest:
            assert not target.exists()
            fields = read_manifest(path)
            for key in ("drc", "display.0000", "wires"):
                assert Path(fields[key]).is_relative_to("epochs/1")
                assert ".." not in fields[key]
                assert (geometry / fields[key]).is_file()
            published.append(fields)
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", observe)
        cold = materialize_step_geometry(tmp_path, "drc")
    assert published == [validate_manifest(manifest, require_drc=True)]
    assert cold["cache_hit"] is False and cold["schema_version"] == 2
    assert set(cold["timings_ms"]) == {
        "lock",
        "resolve",
        "cache_check",
        "import",
        "lef",
        "def",
        "export",
        "sidecars",
        "total",
    }
    assert [call[0] for call in native.method_calls][-5:] == [
        "init_config",
        "init_techlef",
        "init_lefs",
        "read_def",
        "geometry_snapshot_save",
    ]
    native.read_def.assert_called_once_with(str(step.output.def_))
    hot = materialize_step_geometry(tmp_path, "drc")
    assert hot == cold | {"cache_hit": True, "timings_ms": hot["timings_ms"]}
    assert hot["timings_ms"]["total"] >= hot["timings_ms"]["cache_check"] > 0
    native.geometry_snapshot_save.assert_called_once()
    (geometry / published[0]["display.0000"]).unlink()
    assert not materialize_step_geometry(tmp_path, "drc")["cache_hit"]
    assert not materialize_step_geometry(tmp_path, "drc", force=True)["cache_hit"]
    assert all((geometry / name / "keep").exists() for name in ("replay", "power"))
    assert not list(geometry.glob(".materialize-*"))


@pytest.fixture
def native_cts(tmp_path, native, monkeypatch):
    workspace, step = _step(tmp_path, "cts", monkeypatch)
    assert step.directory is not None
    scratch = step.directory / "data/clock_tree"
    scratch.mkdir(parents=True)
    for key, filename in CLOCK_TREE_FILENAMES.items():
        (scratch / filename).write_bytes(key.encode())
    monkeypatch.setattr(artifacts, "reload_step_database", lambda *_: native)
    assert artifacts.reload_and_publish_step_artifacts(
        workspace, step, None, clock_tree_dir=scratch
    )
    native.geometry_snapshot_save.assert_not_called()
    native.clock_tree_graph.assert_not_called()
    assert step.output.geometry_manifest is not None
    marker = read_headless(step.output.geometry_manifest, step="cts")
    assert marker is not None
    assert step.output.dir is not None
    sidecars = step.output.dir / marker["sidecars_dir"]
    assert not (sidecars / "clock_tree_request.json").exists()
    shutil.rmtree(step.directory / "data")
    return step.output.geometry_manifest, sidecars / "clock_tree"


def test_native_clock_tree_cold_and_cached_materialization(tmp_path, native, native_cts):
    manifest, bundle = native_cts
    for epoch, key in enumerate(CLOCK_TREE_FILES, start=1):
        if epoch > 1:
            (bundle / CLOCK_TREE_FILENAMES[key]).write_bytes(b"changed")
        assert not materialize_step_geometry(tmp_path, "cts")["cache_hit"]
        kwargs = native.geometry_snapshot_save.call_args.kwargs
        assert (kwargs["clock_tree_stage"], kwargs["clock_tree_graph"]) == (None, None)
        fields = validate_manifest(manifest)
        assert fields["clock_tree_schema_version"] == "1"
        for part, filename in CLOCK_TREE_FILENAMES.items():
            assert fields[part] == f"epochs/{epoch}/{filename}"
            target = manifest.parent / fields[part]
            assert not target.samefile(bundle / filename)
            assert target.read_bytes() == (bundle / filename).read_bytes()
        assert materialize_step_geometry(tmp_path, "cts")["cache_hit"]
        assert native.geometry_snapshot_save.call_count == epoch


@pytest.mark.parametrize("damage", ["partial", "empty", "symlink", "directory_link", "graph"])
def test_native_tree_revalidated_before_cache_hit(tmp_path, native, native_cts, damage):
    manifest, bundle = native_cts
    assert not materialize_step_geometry(tmp_path, "cts")["cache_hit"]
    before = manifest.read_bytes()
    last = bundle / CLOCK_TREE_FILENAMES["clock_tree_strings"]
    if damage == "graph":
        (bundle.parent / "clock_tree_request.json").write_text('{"stage":"cts","graph":null}')
    elif damage == "directory_link":
        bundle.symlink_to(bundle.rename(tmp_path / "other"))
    elif damage == "symlink":
        last.symlink_to(last.rename(tmp_path / "strings"))
    elif damage == "empty":
        last.write_bytes(b"")
    else:
        last.unlink()
    with pytest.raises(ValueError, match="clock tree"):
        materialize_step_geometry(tmp_path, "cts")
    native.geometry_snapshot_save.assert_called_once()
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("graph", [None, {"clocks": []}])
def test_clock_request_and_new_attempt_invalidate_cache(tmp_path, native, monkeypatch, graph):
    workspace, step = _step(tmp_path, "cts", monkeypatch)
    assert _save_geometry_snapshot(workspace, step, native, clock_tree_graph=graph)
    assert not materialize_step_geometry(tmp_path, "cts")["cache_hit"]
    kwargs = native.geometry_snapshot_save.call_args.kwargs
    assert (kwargs["clock_tree_stage"], kwargs["clock_tree_graph"]) == ("cts", graph)
    assert materialize_step_geometry(tmp_path, "cts")["cache_hit"]
    manifest = step.output.geometry_manifest
    assert manifest is not None
    before = manifest.read_bytes()
    assert _save_geometry_snapshot(workspace, step, native)
    manifest.write_bytes(before)
    assert not materialize_step_geometry(tmp_path, "cts")["cache_hit"]


@pytest.mark.parametrize(
    "failure",
    ["init_config", "init_techlef", "init_lefs", "read_def", "geometry_snapshot_save", "manifest"],
)
def test_failed_forced_export_preserves_old_epoch(tmp_path, native, monkeypatch, failure):
    _, step = _step(tmp_path, "routing", monkeypatch)
    assert step.output.geometry is not None
    manifest = write_manifest(step.output.geometry, 2, epoch=19)
    previous = manifest.read_bytes()
    if failure == "manifest":
        native.geometry_snapshot_save.side_effect = lambda output_dir, **kwargs: write_manifest(
            output_dir, 1, epoch=20
        )
    else:
        getattr(native, failure).side_effect = lambda *args, **kwargs: False
    with pytest.raises((ValueError, OSError)):
        materialize_step_geometry(tmp_path, "routing", force=True)
    assert manifest.read_bytes() == previous
    assert validate_manifest(manifest)["active_epoch"] == "19"
    assert not list(manifest.parent.glob(".materialize-*"))


def test_materialization_cache_matches_requested_schema(tmp_path, native, monkeypatch):
    _, step = _step(tmp_path, "routing", monkeypatch)
    assert step.output.geometry is not None
    assert step.output.geometry_manifest is not None
    write_manifest(step.output.geometry, 1, epoch=19)
    assert materialize_step_geometry(tmp_path, "routing", schema_version=1)["cache_hit"]
    result = materialize_step_geometry(tmp_path, "routing")
    assert not result["cache_hit"]
    assert validate_manifest(step.output.geometry_manifest)["schema_version"] == "2"
    native.geometry_snapshot_save.assert_called_once()


def test_manifest_rename_failure_leaves_only_previous_epoch(tmp_path, native, monkeypatch):
    _, step = _step(tmp_path, "routing", monkeypatch)
    assert step.output.geometry is not None
    manifest = write_manifest(step.output.geometry, 2, epoch=19)
    before = manifest.read_bytes()
    replace = Path.replace

    def fail(path, target):
        if target == manifest:
            assert (manifest.parent / "epochs/1/geometry.wires.bin").is_file()
            assert manifest.read_bytes() == before
            raise OSError("publish failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="publish failed"):
        materialize_step_geometry(tmp_path, "routing", force=True)
    assert manifest.read_bytes() == before
    assert [path.name for path in (manifest.parent / "epochs").iterdir()] == ["19"]
    assert not list(manifest.parent.glob(".materialize-*"))


def test_bad_marker_never_falls_back_to_another_def(tmp_path, native, monkeypatch):
    workspace, step = _step(tmp_path, "routing", monkeypatch)
    assert step.output.geometry is not None
    assert _save_geometry_snapshot(workspace, step, native)
    marker = step.output.geometry / "headless.json"
    data = json.loads(marker.read_text())
    for change in ({"def": "a.pre_edit.def.gz"}, {"step": "cts"}, {"attempt_id": ".."}):
        marker.write_text(json.dumps(data | change))
        with pytest.raises(ValueError):
            materialize_step_geometry(tmp_path, "routing")
    native.read_def.assert_not_called()


def test_lock_serializes_callers_and_rereads_ledger(tmp_path, monkeypatch, native):
    _, step = _step(tmp_path, "routing", monkeypatch)
    entered = Event()

    def run():
        entered.set()
        return materialize_step_geometry(tmp_path, step.name)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with workspace_lock(tmp_path):
            future = pool.submit(run)
            assert entered.wait(5)
            assert not future.done()
            flow = tmp_path / "home/flow.json"
            previous = flow.read_text()
            flow.write_text(previous.replace("Success", "Incomplete"))
        with pytest.raises(ValueError, match="successful"):
            future.result(timeout=5)
        flow.write_text(previous)
        calls = [pool.submit(run) for _ in range(2)]
        assert sorted(call.result(timeout=5)["cache_hit"] for call in calls) == [False, True]
    native.read_def.assert_called_once_with(str(step.output.def_))
    assert step.output.def_ is not None
    step.output.def_.unlink()
    with pytest.raises(ValueError, match="DEF"):
        materialize_step_geometry(tmp_path, step.name, force=True)


@pytest.mark.parametrize("with_legacy_request", [False, True])
def test_headless_materialization_preserves_native_placeopt_clock_tree_binaries(
    tmp_path, native, monkeypatch, with_legacy_request
):
    workspace, step = _step(tmp_path, "cts", monkeypatch)
    assert step.output.geometry is not None
    assert step.output.geometry_manifest is not None
    assert _save_geometry_snapshot(workspace, step, native, skip_clock_tree=not with_legacy_request)
    ct_dir = step.output.geometry / "clock_tree"
    ct_dir.mkdir(parents=True)
    for key in CLOCK_TREE_FILES:
        part = key.removeprefix("clock_tree_")
        (ct_dir / f"geometry.clock_tree.{part}.bin").write_bytes(b"NATIVE_" + part.encode())

    cold = materialize_step_geometry(tmp_path, "cts")
    assert cold["cache_hit"] is False
    kwargs = native.geometry_snapshot_save.call_args.kwargs
    assert (kwargs["clock_tree_stage"], kwargs["clock_tree_graph"]) == (None, None)
    fields = validate_manifest(step.output.geometry_manifest)
    assert fields["clock_tree_schema_version"] == "1"
    for key in CLOCK_TREE_FILES:
        part = key.removeprefix("clock_tree_")
        assert (step.output.geometry / fields[key]).read_bytes() == b"NATIVE_" + part.encode()

    assert materialize_step_geometry(tmp_path, "cts")["cache_hit"] is True
    native.geometry_snapshot_save.assert_called_once()

    # Mutating a native clock-tree binary via atomic replace invalidates the cache.
    timing_bin = ct_dir / "geometry.clock_tree.timing.bin"
    timing_bin.unlink()
    timing_bin.write_bytes(b"UPDATED_TIMING")
    refreshed = materialize_step_geometry(tmp_path, "cts")
    assert refreshed["cache_hit"] is False
    updated_fields = validate_manifest(step.output.geometry_manifest)
    assert (step.output.geometry / updated_fields["clock_tree_timing"]).read_bytes() == (
        b"UPDATED_TIMING"
    )

    # Schema v1 materialization must fail closed when native v2 clock-tree binaries exist.
    with pytest.raises(ValueError, match="schema_version=2"):
        materialize_step_geometry(tmp_path, "cts", schema_version=1)

    # Corrupt/partial native clock-tree directory fails closed instead of silently dropping timing.
    (ct_dir / "geometry.clock_tree.nodes.bin").unlink()
    with pytest.raises(ValueError, match="native clock tree"):
        materialize_step_geometry(tmp_path, "cts")

    # Deleting the entire declared native clock-tree directory fails closed when marker requires it.
    shutil.rmtree(ct_dir)
    if not with_legacy_request:
        with pytest.raises(ValueError, match="Missing native clock tree directory"):
            materialize_step_geometry(tmp_path, "cts")
