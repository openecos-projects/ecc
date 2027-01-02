"""Physical Replay anchors, worker-bound input ownership, and seekable patch state."""

import json
import os
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccStep, OriginDesign, Workspace
from chipcompiler.data.artifacts.geometry import CLOCK_TREE_FILES
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_request,
    write_response,
)
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.engine.step.input_bindings import bind_design_inputs
from chipcompiler.engine.step.worker.runner import _build_requested_step
from chipcompiler.replay.artifacts import freeze_input_geometry, manifest_object_count
from chipcompiler.replay.capture import capture_native, capture_step
from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.publish import publish
from chipcompiler.replay.retention import discard_capture
from chipcompiler.replay.storage import atomic_json, read_json
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.tools import eda
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.replay import resolve_input_geometry
from test.geometry_fixture import write_manifest

CELL = {"kind": "instance", "bbox": [0, 0, 10, 20]}
WIRE = {"kind": "wire", "bbox": [0, 0, 20, 1]}


def _recording(step):
    root = step.output.geometry / "replay"
    pointer = read_json(root / "manifest.json")
    assert pointer["status"] == "complete", pointer
    manifest = root / pointer["manifest"]
    return manifest.parent, read_json(manifest)


@pytest.fixture
def upstream(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    source = tmp_path / STEP_DIRECTORIES["routing"]
    mirror = source / "output"
    write_manifest(mirror / "geometry", epoch=99)
    (mirror / "chip.def").write_text("unaccepted mirror")
    design = DesignFiles(def_=mirror / "chip.def")
    response = StepResponse(
        step="routing",
        tool="placeopt",
        attempt_id="accepted",
        status=ResponseStatus.SUCCESS,
        design=design,
        design_states=frozenset(),
        outputs={},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )
    request = StepRequest(
        workspace_directory=tmp_path,
        step="filler",
        tool="ecc",
        step_directory=STEP_DIRECTORIES["filler"],
        attempt_id="worker",
        inputs=StepInputs(design=design),
        design_source=UpstreamResponse(source.name, "accepted"),
        upstream={},
        final_step=False,
        layout_image=False,
    )
    return workspace, source, request, response


def test_legacy_input_requires_the_accepted_mirror(upstream):
    workspace, source, request, response = upstream
    write_request(request)
    step = _build_requested_step(workspace, request)
    assert resolve_input_geometry(workspace, step) is None
    write_response(source, response)
    assert resolve_input_geometry(workspace, step) == source / "output/geometry/geometry.manifest"
    write_response(source, replace(response, attempt_id="superseded"))
    assert resolve_input_geometry(workspace, step) is None


@pytest.fixture
def generation_worker(upstream):
    """Commit real artifacts and keep the worker's accepted input pin live through capture."""
    workspace, source, request, response = upstream
    store = GenerationStore(source, "routing")
    staging = store.prepare_staging("accepted")
    geometry = staging / "output/geometry"
    manifest = write_manifest(geometry, epoch=7)
    with manifest.open("a") as stream:
        for key in CLOCK_TREE_FILES:
            (geometry / f"epochs/7/{key}.bin").write_bytes(b"tree")
            stream.write(f"{key}=epochs/7/{key}.bin\n")
    (geometry / "epochs/7/geometry.instances.bin").write_bytes(b"accepted instances")
    (geometry / "unrelated.bin").write_bytes(b"not referenced")
    (staging / "output/chip.def").write_text("accepted DEF")
    write_response(staging, response)
    head = store.commit_generation("accepted").head
    request = replace(
        request,
        design_source=UpstreamResponse(
            source.name, "accepted", head.manifest_sha256, require_committed=True
        ),
    )
    write_request(request)
    with ExitStack() as pins:
        bound = bind_design_inputs(request, pins)
        step = _build_requested_step(workspace, bound)
        assert isinstance(step, EccStep)
        output = source / ".generations/accepted/output"
        assert step.input.def_ == output / "chip.def"
        yield workspace, step, output / "geometry"


@pytest.mark.parametrize("version, final_count", [(1, 1), (2, None)])
def test_worker_freezes_only_the_sealed_input_bundle(generation_worker, version, final_count):
    workspace, step, source = generation_worker
    assert resolve_input_geometry(workspace, step) == source / "geometry.manifest"
    native = Mock()

    def run(_workspace, _step, module):
        capture_native(module)
        manifest = write_manifest(step.output.geometry, version, epoch=8)
        capture_native(module, final=True, final_geometry_manifest=manifest)
        return True

    assert eda.run_step_with_capture(workspace, step, native, run)
    native.ecc.replay_geometry.assert_not_called()
    directory, recording = _recording(step)
    frozen = directory / "input_geometry"
    assert not (directory / "input_geometry.tmp").exists()
    assert not (frozen / "unrelated.bin").exists()
    files = {
        p.relative_to(source).as_posix(): fingerprint(p)
        for p in [source / "geometry.manifest", *(source / "epochs/7").iterdir()]
    }
    assert recording["input_geometry"] == {
        "manifest": "geometry.manifest",
        "files": files,
        "clock_tree": True,
    }
    assert recording["geometry_detail"] == "physical_bounds"
    if version == 2:
        assert "epochs/8/geometry.instances.bin" in recording["shared_geometry"]["files"]
    assert all(not name.startswith("input_geometry/") for name in recording["files"])
    from chipcompiler.utility.permissions import default_file_mode

    for name, digest in files.items():
        original, copy = source / name, frozen / name
        assert fingerprint(copy) == digest
        assert not original.samefile(copy)
        assert original.stat().st_nlink == copy.stat().st_nlink == 1
        assert S_IMODE(original.stat().st_mode) == default_file_mode()
        assert S_IMODE(copy.stat().st_mode) == 0o644
    for folder in (frozen, frozen / "epochs", frozen / "epochs/7"):
        assert S_IMODE(folder.stat().st_mode) == 0o755
    frames = recording["frames"]
    assert [f["geometry_ref"] for f in frames] == ["input", "final"]
    assert [(f["clip_kind"], f["clip_seconds"]) for f in frames] == [
        ("hold", 0.35),
        ("reveal", 0.5),
    ]
    assert [f["object_count"] for f in frames] == [None, final_count]
    for i, frame in enumerate(frames):
        assert (frame["encoding"], frame["checkpoint"]) == ("json+geometry_ref", True)
        assert read_json(directory / frame["path"]) == {
            "sequence": i,
            "base_revision": i - 1,
            "checkpoint": True,
            "base_checkpoint": None,
            "upsert": {},
            "translate": {},
            "remove": [],
            "touched": [],
            "deleted": {},
            "restored": [],
        }


def test_sealed_lazy_routing_uses_native_input_on_filler_resume(upstream):
    workspace, source, request, response = upstream
    workspace.parameters.data.update({"geometry": {"mode": "lazy"}, "replay": {"enabled": False}})
    store = GenerationStore(source, "routing")
    staging = store.prepare_staging("accepted")
    routed = build_step(
        workspace,
        "routing",
        None,
        None,
        step_directory=staging,
        output_def=staging / "output/chip.def",
        tool="placeopt",
    )
    assert routed.output.dir is not None and routed.output.def_ is not None
    routed.output.dir.mkdir(parents=True, exist_ok=True)
    routed.output.def_.write_text("accepted DEF")
    assert runner._save_geometry_snapshot(workspace, routed, Mock())
    write_response(staging, response)
    head = store.commit_generation("accepted").head
    request = replace(
        request,
        design_source=UpstreamResponse(
            source.name, "accepted", head.manifest_sha256, require_committed=True
        ),
    )
    write_request(request)
    workspace.parameters.data["replay"]["enabled"] = True
    native = Mock()
    native.ecc.replay_geometry.return_value = json.dumps({"inst:accepted": CELL})
    with ExitStack() as pins:
        step = _build_requested_step(workspace, bind_design_inputs(request, pins))
        assert isinstance(step, EccStep)
        assert step.input.def_ is not None
        assert step.input.def_.read_text() == "accepted DEF"
        assert (source / "output/geometry/geometry.manifest").exists()
        assert resolve_input_geometry(workspace, step) is None
        with capture_step(workspace, step) as outcome:
            assert runner.get_eda_instance(workspace, step, native) is native
            capture_native(native, final=True)
            outcome["ok"] = True
    directory, recording = _recording(step)
    first = recording["frames"][0]
    assert read_json(directory / first["path"])["upsert"] == {"inst:accepted": CELL}


def test_unverified_generation_never_falls_through_to_mirror(generation_worker):
    workspace, step, source = generation_worker
    side = source / "epochs/7/geometry.instances.bin"
    side.chmod(0o644)
    side.write_bytes(b"changed")
    side.chmod(0o444)
    native = Mock()
    native.ecc.replay_geometry.return_value = json.dumps({"inst:actual": CELL})
    with capture_step(workspace, step) as outcome:
        capture_native(native)
        capture_native(native, final=True)
        outcome["ok"] = True
    directory, recording = _recording(step)
    assert "input_geometry" not in recording
    first = recording["frames"][0]
    assert read_json(directory / first["path"])["upsert"] == {"inst:actual": CELL}


@pytest.mark.parametrize("step_name", ["routing", "filler", "cts"])
def test_input_eligibility_and_unavailable_cleanup(tmp_path, step_name):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    step = build_step(workspace, step_name, None, None)
    build_step_space(step)
    resolver = Mock(return_value=write_manifest(tmp_path / "previous"))
    native = Mock()
    native.ecc.replay_geometry.return_value = "{}"
    with capture_step(workspace, step, resolve_input_geometry=resolver):
        capture_native(native)
        capture = Path(os.environ["ECC_REPLAY_CAPTURE_DIR"])
        frozen = capture.parent / "input_geometry"
        assert frozen.exists() is (step_name != "cts")
        assert resolver.called is (step_name != "cts")
        assert native.ecc.replay_geometry.called is (step_name == "cts")
    assert not frozen.exists()
    assert not capture.exists()


def test_failed_freeze_is_atomic_and_cleanup_handles_interrupted_attempts(tmp_path, monkeypatch):
    source = write_manifest(tmp_path / "previous", epoch=1)
    directory = tmp_path / "attempts/a"
    directory.mkdir(parents=True)
    target = directory / "input_geometry"
    staging = directory / "input_geometry.tmp"

    def fail_copy(origin, destination):
        assert not target.exists() and staging in destination.parents
        destination.write_bytes(b"partial")
        raise OSError("out of space")

    monkeypatch.setattr("chipcompiler.replay.artifacts.shutil.copy2", fail_copy)
    with pytest.raises(OSError, match="out of space"):
        freeze_input_geometry(source, target)
    assert not target.exists() and not staging.exists()
    staging.mkdir()
    target.mkdir()
    (directory / "capture").mkdir()
    discard_capture(tmp_path, "a")
    assert not list(directory.iterdir())


@pytest.mark.parametrize(
    "header,count",
    [
        ("schema_version=2\nshape_count=11\ninstance_count=7\nwire_count=99", None),
        ("shapes=0\ninstances=0", None),
        ("schema_version=1\nshape_count=6\ninstance_count=3", 6),
        ("shapes=epochs/7/shapes.bin\ninstances=epochs/7/instances.bin", None),
        ("schema_version=1\nshape_count=-1", None),
        ("", None),
    ],
)
def test_counts_are_header_only(tmp_path, header, count):
    manifest = tmp_path / "geometry.manifest"
    manifest.write_text(header)
    assert manifest_object_count(manifest) == count


def _process(tmp_path, edits, *, initial=None):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    step = build_step(workspace, "routing", None, None)
    build_step_space(step)
    source = write_manifest(tmp_path / "upstream", epoch=1) if initial is None else None
    native = Mock()
    native.ecc.replay_geometry.return_value = json.dumps(initial)
    with capture_step(workspace, step, resolve_input_geometry=lambda *_: source) as outcome:
        capture_native(native)
        capture = Path(os.environ["ECC_REPLAY_CAPTURE_DIR"])
        for seq, (scope, objects, remove) in enumerate(edits, 1):
            atomic_json(
                capture / f"sample-{seq}.json",
                dict(
                    sequence=seq,
                    elapsed_ns=seq,
                    phase="route",
                    subflow="route",
                    state_domain="algorithm_state",
                    scope=scope,
                    objects=objects,
                    remove=remove,
                ),
            )
        assert step.output.geometry
        final = write_manifest(step.output.geometry, epoch=2)
        capture_native(native, final=True, final_geometry_manifest=final)
        outcome["ok"] = True
    directory, recording = _recording(step)
    frames = recording["frames"]
    return frames, [read_json(directory / f["path"]) for f in frames]


def test_input_relative_checkpoint_matches_sequential_routing(tmp_path):
    changed = {**WIRE, "bbox": [0, 0, 40, 1]}
    edits = [
        ("patch", {"signal": WIRE}, ["input_only", "back"]),
        ("routing", {"signal": WIRE, "temporary": WIRE}, []),
        ("routing", {"signal": changed}, []),
        ("patch", {"back": CELL}, []),
        *[("patch", {}, [])] * 29,
    ]
    frames, deltas = _process(tmp_path, edits)
    assert all(f["object_count"] is None for f in frames[1:-1])
    assert deltas[1]["remove"] == ["back", "input_only"]
    assert deltas[2]["replace_scope"] == "routing"
    assert deltas[2]["upsert"] == {"signal": WIRE, "temporary": WIRE}
    assert deltas[3]["remove"] == ["temporary"]
    assert "replace_scope" not in deltas[3]
    assert frames[-2]["encoding"] == "json+base"
    anchor = deltas[-2]
    assert anchor["checkpoint"] and anchor["base_checkpoint"] == 0
    assert anchor["replace_scope"] == "routing"
    assert anchor["remove"] == ["input_only"]
    assert anchor["upsert"] == {"signal": changed, "back": CELL}
    power = {**WIRE, "net_kind": "power"}
    base = {"power": power, "old": WIRE, "input_only": CELL, "back": CELL, "kept": CELL}

    def replay(patches):
        scene = base.copy()
        for patch in patches:
            if patch.get("replace_scope") == "routing":
                scene = {
                    k: v
                    for k, v in scene.items()
                    if v["kind"] != "wire" or v.get("net_kind", "signal") != "signal"
                }
            for key in patch["remove"]:
                scene.pop(key, None)
            scene.update(patch["upsert"])
        return scene

    assert (
        replay(deltas[1:-2])
        == replay([anchor])
        == {"power": power, "kept": CELL, "signal": changed, "back": CELL}
    )
    assert (frames[-1]["clip_kind"], frames[-1]["clip_seconds"]) == ("hold", 0.0)
    assert deltas[-1]["touched"] == ["back"]


def test_large_routing_checkpoint_keeps_scope_and_explicit_encoding(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_REPLAY_BINARY_MIN_OBJECTS", "1")
    route = {"wire": {**WIRE, "name": "x" * (1024 * 1024)}}
    frames, deltas = _process(tmp_path, [("routing", route, [])])
    assert [f["encoding"] for f in frames] == [
        "json+geometry_ref",
        "gzip+json+base",
        "json+geometry_ref",
    ]
    assert deltas[1]["replace_scope"] == "routing"
    assert deltas[1]["upsert"] == route
    assert deltas[1]["base_checkpoint"] == 0


def test_full_sample_ends_input_reuse_and_restarts_complete_counts(tmp_path):
    edits = [
        ("patch", {}, ["input_only"]),
        ("full", {"inst:x": CELL}, []),
        ("patch", {"inst:y": CELL}, []),
    ]
    frames, deltas = _process(tmp_path, edits)
    assert [f["object_count"] for f in frames] == [None, None, 1, 2, None]
    assert [f["checkpoint"] for f in frames] == [True, False, True, False, True]
    assert deltas[2]["base_checkpoint"] is None
    assert deltas[2]["upsert"] == {"inst:x": CELL}
    assert deltas[2]["remove"] == []


def test_final_reference_keeps_semantic_state_with_canonical_names(tmp_path):
    moved = {**CELL, "bbox": [1, 0, 11, 20]}
    initial = {"inst:move": CELL, "inst:reborn": CELL}
    edits = [
        ("patch", {"inst:move": moved}, ["inst:reborn"]),
        ("patch", {"inst:move": CELL, "inst:reborn": moved}, []),
        ("patch", {}, ["inst:reborn"]),
    ]
    frames, deltas = _process(tmp_path, edits, initial=initial)
    assert "inst:reborn#birth:1" in deltas[2]["upsert"]
    assert frames[-1]["geometry_ref"] == "final"
    assert deltas[-1] == {
        "sequence": 4,
        "base_revision": 3,
        "checkpoint": True,
        "base_checkpoint": None,
        "upsert": {},
        "translate": {},
        "remove": [],
        "touched": ["inst:move", "inst:reborn"],
        "deleted": {"inst:reborn": moved},
        "restored": ["inst:move"],
    }


@pytest.mark.parametrize("failure", ["missing", "nonempty", "unknown"])
def test_rejects_invalid_reference_envelopes(tmp_path, failure):
    atomic_json(
        tmp_path / "attempts/a/capture/native-final.json",
        dict(
            sequence=0,
            elapsed_ns=0,
            phase="save",
            subflow="save",
            state_domain="native_committed",
            scope="geometry_ref",
            geometry_ref="other" if failure == "unknown" else "final",
            objects={"cell": CELL} if failure == "nonempty" else {},
        ),
    )
    with pytest.raises(ValueError, match="reference"):
        publish(tmp_path, "a", "routing", "placeopt", 0)


@pytest.mark.parametrize("saved", [False, True], ids=["failure", "no-op"])
def test_stale_snapshot_falls_back_to_native_final(tmp_path, monkeypatch, saved):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    step = build_step(workspace, "routing", None, None)
    build_step_space(step)
    assert step.output.geometry
    write_manifest(step.output.geometry)
    module = Mock()
    module.ecc.replay_geometry.return_value = json.dumps({"inst:actual": CELL})
    module.geometry_snapshot_save.return_value = saved
    monkeypatch.setattr(runner, "json_read", lambda _: {})
    capture = tmp_path / "capture"
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    assert runner.save_data(workspace, step, module) is saved
    module.ecc.replay_geometry.assert_called_once_with()
    assert read_json(capture / "native-final.objects.raw") == {"inst:actual": CELL}
