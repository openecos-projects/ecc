"""Replay lifecycle and producer contract, independent of installed EDA binaries."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.replay.capture import atomic_json, capture_step, publish, read_settings
from test.geometry_fixture import write_manifest


def sample(directory, sequence, objects, *, scope=None, final=False):
    atomic_json(
        directory / f"{sequence}.json",
        {
            "sequence": sequence,
            "elapsed_ns": sequence * 100,
            "phase": "writeback" if final else "iteration",
            "subflow": "place",
            "state_domain": "native_committed" if final else "algorithm_state",
            "scope": scope,
            "objects": objects,
        },
    )


def instance(x):
    return {"kind": "instance", "bbox": [x, 0, x + 10, 10]}


def test_diffs_preserve_input_pdn_and_checkpoint_touched_state(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    baseline = {"inst:a": instance(0), "pg:p": {"kind": "pdn", "bbox": [0, 0, 5, 90]}}
    sample(capture, 0, baseline)
    sample(capture, 1, {"inst:a": instance(20), "inst:b": instance(40)}, scope="instances")
    sample(capture, 2, {"inst:a": instance(0)}, scope="instances", final=True)
    publish(tmp_path, "a", "placement", "placeopt", 300)
    manifest = json.loads((tmp_path / "attempts/a/manifest.json").read_text())
    frames = [
        json.loads((tmp_path / "attempts/a" / f["path"]).read_text()) for f in manifest["frames"]
    ]
    assert frames[0]["touched"] == []
    assert frames[1]["upsert"] == {"inst:b": instance(40)}
    assert frames[1]["translate"] == {"inst:a": [20, 0]}
    assert manifest["schema"] == "ecos.replay.v2"
    assert frames[-1]["base_checkpoint"] == 0
    assert frames[-1]["upsert"] == {}
    assert frames[-1]["remove"] == []
    assert manifest["frames"][-1]["encoding"] == "json+base"
    assert frames[0]["upsert"] == baseline
    assert frames[-1]["touched"] == ["inst:a", "inst:b"]
    assert not capture.exists()


def test_macro_scope_does_not_delete_standard_cells(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    sample(capture, 0, {"inst:a": instance(0), "inst:m": {"kind": "macro", "bbox": [0, 0, 50, 50]}})
    sample(
        capture,
        1,
        {"inst:m": {"kind": "macro", "bbox": [20, 0, 70, 50]}},
        scope="macros",
        final=True,
    )
    publish(tmp_path, "a", "macro_placement", "ecc", 100)
    end = json.loads((tmp_path / "attempts/a/subflows/000/frames/000001.json").read_text())
    assert end["upsert"]["inst:a"] == instance(0)
    assert end["touched"] == ["inst:m"]


@pytest.fixture
def execution(tmp_path):
    workspace = SimpleNamespace(directory=tmp_path, parameters=SimpleNamespace(data={}))
    step = SimpleNamespace(
        name="placement",
        tool="placeopt",
        output=SimpleNamespace(geometry=tmp_path / "placement_placeopt/output/geometry"),
    )
    return workspace, step


@pytest.mark.parametrize("snapshot,record", [(True, False), (False, True)])
@pytest.mark.parametrize("existing", [True, False])
def test_disabled_rerun_invalidates_old_attempt(execution, monkeypatch, snapshot, record, existing):
    workspace, step = execution
    workspace.parameters.data.update(geometry={"snapshot": snapshot}, replay={"enabled": record})
    root = step.output.geometry / "replay"
    if existing:
        atomic_json(root / "manifest.json", {"status": "complete", "attempt_id": "old"})
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", "/inherited")
    monkeypatch.setenv("ECC_REPLAY_EXTERNAL", "external")
    with capture_step(workspace, step) as outcome:
        assert not any(key.startswith("ECC_REPLAY_") for key in os.environ)
        os.environ["ECC_REPLAY_NEW"] = "tool"
        outcome["ok"] = True
    if existing:
        assert json.loads((root / "manifest.json").read_text())["status"] == "stale"
    else:
        assert not root.exists()
    assert os.environ["ECC_REPLAY_CAPTURE_DIR"] == "/inherited"
    assert os.environ["ECC_REPLAY_EXTERNAL"] == "external"
    assert "ECC_REPLAY_NEW" not in os.environ
    assert not (root / "attempts").exists()


@pytest.mark.parametrize("failed", [False, True])
def test_success_and_failure_publish_different_terminal_states(execution, failed, caplog):
    workspace, step = execution
    with (
        caplog.at_level("WARNING", logger="chipcompiler.replay.capture"),
        capture_step(workspace, step) as outcome,
    ):
        sample(
            Path(os.environ["ECC_REPLAY_CAPTURE_DIR"]),
            0,
            {"inst:a": instance(0)},
            final=True,
        )
        outcome["ok"] = not failed
    pointer = json.loads((step.output.geometry / "replay/manifest.json").read_text())
    assert pointer["status"] == ("unavailable" if failed else "complete")
    if failed:
        assert pointer["reason"] == "EDA step failed without a replayable diagnostic"
        assert not [rec for rec in caplog.records if "Replay unavailable for" in rec.getMessage()]


def test_unexpected_replay_failure_on_successful_step_still_warns(execution, caplog):
    workspace, step = execution
    with (
        caplog.at_level("WARNING", logger="chipcompiler.replay.capture"),
        capture_step(workspace, step) as outcome,
    ):
        outcome["ok"] = True
    pointer = json.loads((step.output.geometry / "replay/manifest.json").read_text())
    assert pointer["status"] == "unavailable"
    assert any("Replay unavailable for placement:" in rec.getMessage() for rec in caplog.records)


def test_missing_final_and_failed_sampler_never_publish(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    sample(capture, 0, {"inst:a": instance(0)})
    with pytest.raises(ValueError, match="committed"):
        publish(tmp_path, "a", "placement", "placeopt", 10)
    atomic_json(capture / "error.json", {"error": "disk full"})
    with pytest.raises(ValueError, match="capture failed"):
        publish(tmp_path, "a", "placement", "placeopt", 10)
    assert not (tmp_path / "manifest.json").exists()


def test_settings_default_to_enabled_and_require_a_boolean(execution):
    workspace, _ = execution
    assert read_settings(workspace) is True
    workspace.parameters.data["replay"] = {}
    assert read_settings(workspace) is True
    workspace.parameters.data["replay"] = {"enabled": False}
    assert read_settings(workspace) is False
    workspace.parameters.data["geometry"] = {"snapshot": False}
    workspace.parameters.data["replay"] = {"enabled": True}
    assert read_settings(workspace) is False
    assert workspace.parameters.data["replay"] == {"enabled": True}
    workspace.parameters.data["replay"] = {"enabled": "false"}
    with pytest.raises(ValueError, match="boolean"):
        read_settings(workspace)


def test_all_standard_flow_steps_are_supported_for_replay():
    from chipcompiler.replay.capture import SUPPORTED
    from chipcompiler.rtl2gds.builder import rtl2gds_step_names

    assert set(rtl2gds_step_names()) <= SUPPORTED


def test_report_only_steps_publish_real_subflow_timeline(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    capture.mkdir(parents=True)
    (capture / "subflows.jsonl").write_text(
        '{"name":"run yosys","state":"Success","elapsed_ns":100}\n'
        '{"name":"analysis","state":"Success","elapsed_ns":200}\n'
        '{"name":"interrupted","state":',
        encoding="utf-8",
    )
    publish(tmp_path, "a", "synthesis", "yosys", 200)
    manifest = json.loads((tmp_path / "attempts/a/manifest.json").read_text())
    assert manifest["geometry_detail"] == "report_only"
    assert [frame["subflow"] for frame in manifest["frames"]] == ["run yosys", "analysis"]
    assert [frame["state_domain"] for frame in manifest["frames"]] == [
        "analysis_state",
        "analysis_complete",
    ]


def test_report_only_step_without_geometry_path_still_publishes(tmp_path):
    workspace = SimpleNamespace(
        directory=tmp_path,
        parameters=SimpleNamespace(data={"replay": {"enabled": True}}),
    )
    step_dir = tmp_path / "Synthesis_yosys"
    step = SimpleNamespace(
        name="synthesis",
        tool="yosys",
        directory=step_dir,
        output=SimpleNamespace(dir=step_dir / "output"),
    )
    with capture_step(workspace, step) as outcome:
        from chipcompiler.replay.capture import capture_subflow

        capture_subflow("run yosys", "Success")
        outcome["ok"] = True
    replay_root = step_dir / "output/geometry/replay"
    pointer = json.loads((replay_root / "manifest.json").read_text())
    manifest = json.loads((replay_root / pointer["manifest"]).read_text())
    assert manifest["geometry_detail"] == "report_only"


def test_partial_samples_preserve_master_and_orientation(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    baseline = {"inst:a": {**instance(0), "master": "BUF_X1", "orient": 1}}
    sample(capture, 0, baseline)
    sample(capture, 1, {"inst:a": instance(0)}, scope="instances")
    sample(capture, 2, {"inst:a": {**instance(0), "master": "BUF_X2", "orient": 1}}, final=True)
    publish(tmp_path, "a", "placement", "placeopt", 300)
    directory = tmp_path / "attempts/a/subflows/000/frames"
    assert "touched_add" not in json.loads((directory / "000001.json").read_text())
    assert json.loads((directory / "000002.json").read_text())["touched"] == ["inst:a"]


def test_completion_artifacts_exclude_stale_metrics_and_maps(tmp_path):
    from chipcompiler.replay.results import collect_results

    feature = tmp_path / "feature"
    category = feature / "density_map"
    category.mkdir(parents=True)
    layout, current, stale = [
        category / name for name in ("layout.csv", "current.csv", "stale.csv")
    ]
    metrics = tmp_path / "qor_metrics.json"
    metrics.write_text(
        '{"metrics": [{"id": "area", "value": 20}, '
        '{"id": "runtime_seconds", "category": "runtime", "value": 99}]}'
    )
    for path in (layout, current, stale):
        path.write_text("1,2,3\n")
    for path in (layout, current, metrics):
        os.utime(path, ns=(200, 200))
    os.utime(stale, ns=(50, 50))
    step = SimpleNamespace(
        name="placement",
        feature=SimpleNamespace(dir=feature),
        analysis=SimpleNamespace(qor_metrics=metrics),
    )
    directory = tmp_path / "attempt"
    result = collect_results(step, directory, 100)
    assert result == {
        "result_metrics": [{"id": "area", "value": 20}],
        "maps": "subflows/run-placement/overlays/maps",
        "unavailable": [],
    }
    copied = directory / result["maps"] / "density_map"
    assert sorted(p.name for p in copied.iterdir()) == ["current.csv", "layout.csv"]
    assert collect_results(step, tmp_path / "next-attempt", 300) == {
        "result_metrics": [],
        "unavailable": [],
    }


def test_runner_boundaries_include_stages_without_geometry(tmp_path, monkeypatch):
    from chipcompiler.replay.capture import capture_subflow

    capture = tmp_path / "attempts/a/capture"
    sample(capture, 0, {"inst:a": instance(0)})
    sample(capture, 1, {"inst:a": instance(5)}, final=True)
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "100")
    ticks = iter((125, 250, 300))
    monkeypatch.setattr("chipcompiler.replay.capture.time.monotonic_ns", lambda: next(ticks))
    capture_subflow("load data", "Success")
    capture_subflow("run placement", "Success")
    capture_subflow("analysis", "Success")
    publish(tmp_path, "a", "placement", "placeopt", 300)
    manifest = json.loads((tmp_path / "attempts/a/manifest.json").read_text())
    assert manifest["subflow_timing"] == [
        {"name": "load data", "state": "Success", "start_ns": 0, "end_ns": 25},
        {"name": "run placement", "state": "Success", "start_ns": 25, "end_ns": 150},
        {"name": "analysis", "state": "Success", "start_ns": 150, "end_ns": 200},
    ]
    assert not capture.exists()


def test_floorplan_timing_uses_native_stage_end_not_batched_ledger(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    sample(capture, 0, {"inst:a": instance(0)})
    sample(capture, 1, {"inst:a": instance(1)})
    sample(capture, 2, {"inst:a": instance(2)}, final=True)
    raw = capture / "1.json"
    frame = json.loads(raw.read_text())
    frame["subflow"] = "create tracks"
    atomic_json(raw, frame)
    (capture / "subflows.jsonl").write_text(
        json.dumps({"name": "create tracks", "state": "Success", "elapsed_ns": 180})
        + "\n\n"
        + json.dumps({"name": "tap cell", "state": "Success", "elapsed_ns": 180})
    )
    publish(tmp_path, "a", "post_floorplan", "ecc", 300)
    manifest = json.loads((tmp_path / "attempts/a/manifest.json").read_text())
    assert manifest["subflow_timing"] == [
        {"name": "create tracks", "state": "Success", "start_ns": 100, "end_ns": 100},
        {"name": "tap cell", "state": "Success", "start_ns": 100, "end_ns": 100},
    ]


@pytest.mark.parametrize(
    "begin,end,expected", [(20, 80, (20, 80)), (-10, -5, (0, 0)), (200, 150, (200, 200))]
)
def test_subflow_ongoing_and_success_form_one_timed_node(tmp_path, begin, end, expected):
    capture = tmp_path / "attempts/a/capture"
    sample(capture, 0, {"inst:a": instance(0)})
    sample(capture, 1, {"inst:a": instance(5)}, final=True)
    (capture / "subflows.jsonl").write_text(
        "\n".join(
            json.dumps(dict(name="run placement", state=state, elapsed_ns=elapsed))
            for state, elapsed in [("Ongoing", begin), ("Success", end)]
        )
    )
    publish(tmp_path, "a", "placement", "placeopt", 100)
    manifest = json.loads((tmp_path / "attempts/a/manifest.json").read_text())
    assert manifest["subflow_timing"] == [
        {
            "name": "run placement",
            "state": "Success",
            "start_ns": expected[0],
            "end_ns": expected[1],
        }
    ]
    assert manifest["duration_ns"] == max(100, expected[1])


def test_deleted_name_reuse_gets_a_new_lifetime_and_retains_deletion_marker(tmp_path):
    root = tmp_path / "replay"
    capture = root / "attempts/a/capture"
    capture.mkdir(parents=True)
    for i, objects in enumerate([{"inst:a": instance(0)}, {}, {"inst:a": instance(10)}]):
        sample(capture, i, objects, final=i == 2)
    publish(root, "a", "placement", "ecc", 10**12)
    manifest = json.loads((root / "attempts/a/manifest.json").read_text())
    final = json.loads((root / "attempts/a" / manifest["frames"][-1]["path"]).read_text())
    assert set(final["upsert"]) == {"inst:a#birth:1"}
    assert set(final["deleted"]) == {"inst:a"}
    assert final["restored"] == []


def test_route_replacement_preserves_power_and_pin_vias(tmp_path):
    capture = tmp_path / "attempts/a/capture"
    baseline = {
        "power": {"kind": "via", "net_kind": "power", "bbox": [0, 0, 2, 2]},
        "pin": {"kind": "via", "net_kind": "pin", "bbox": [4, 4, 6, 6]},
        "old": {"kind": "via", "net_kind": "signal", "bbox": [8, 8, 10, 10]},
    }
    routed = {"new": {"kind": "wire", "bbox": [10, 10, 20, 20]}}
    sample(capture, 0, baseline)
    sample(capture, 1, routed, scope="routing", final=True)
    publish(tmp_path, "a", "routing", "placeopt", 100)
    final = json.loads((tmp_path / "attempts/a/subflows/000/frames/000001.json").read_text())
    assert final["upsert"] == {"power": baseline["power"], "pin": baseline["pin"], **routed}


def test_v2_compressed_frame_declares_encoding_and_round_trips(tmp_path):
    import gzip

    from chipcompiler.replay.delta import write_frame

    payload = {"large": "captured" * 160000}
    path, encoding = write_frame(tmp_path, "frames/0.json", payload)
    assert encoding == "gzip+json"
    assert json.loads(gzip.decompress((tmp_path / path).read_bytes())) == payload
    assert (tmp_path / path).stat().st_size < 20000


@pytest.mark.parametrize("final_elapsed", [-1, 100])
def test_native_final_follows_equal_or_later_events(tmp_path, final_elapsed):
    capture = tmp_path / "attempts/a/capture"
    for filename, elapsed, domain in [
        ("native-final", final_elapsed, "native_committed"),
        ("event", 100, "analysis_state"),
        ("native-input", 100, "native_input"),
    ]:
        atomic_json(
            capture / f"{filename}.json",
            dict(
                sequence=0,
                elapsed_ns=elapsed,
                phase=domain,
                state_domain=domain,
                subflow="analysis",
                objects={},
            ),
        )
    publish(tmp_path, "a", "sta", "ecc", 50)
    manifest = json.loads((capture.parent / "manifest.json").read_text())
    assert [(f["state_domain"], f["elapsed_ns"]) for f in manifest["frames"]] == [
        ("native_input", 100),
        ("analysis_state", 100),
        ("native_committed", 100),
    ]
    assert manifest["duration_ns"] == 100


@pytest.mark.parametrize(
    "patch,expected",
    [
        ({"bbox": [3, 0, 13, 10]}, {"A": {"position": [4, 1]}}),
        ({"bbox": [3, 0, 14, 10]}, {}),
        ({"bbox": [3, 0, 13, 10], "orient": "S"}, {}),
    ],
)
def test_sparse_pin_translation_needs_rigid_unrotated_motion(tmp_path, patch, expected):
    capture = tmp_path / "attempts/a/capture"
    pins = {"A": {"position": [1, 1]}, "bad": 0, "short": {"position": [1]}}
    sample(capture, 0, {"i": {**instance(0), "orient": "N", "pins": pins}})
    sample(capture, 1, {"i": {"kind": "instance", **patch}}, scope="instances", final=True)
    publish(tmp_path, "a", "placement", "ecc", 1)
    manifest = json.loads((capture.parent / "manifest.json").read_text())
    frame = json.loads((capture.parent / manifest["frames"][-1]["path"]).read_text())
    assert frame["upsert"]["i"].get("pins", {}) == expected


@pytest.mark.parametrize("snapshot", [True, False])
def test_read_only_geometry_capture(execution, snapshot):
    from unittest.mock import Mock

    from chipcompiler.replay.capture import capture_native

    workspace, step = execution
    workspace.parameters.data["replay"] = {"enabled": True}
    step.name = "sta"
    geometry = step.output.geometry
    manifest = geometry / "geometry.manifest" if snapshot else None
    step.output.geometry_manifest = manifest
    native = Mock()
    scene = {"inst:a": instance(0)}
    native.ecc.replay_geometry.return_value = json.dumps(scene)
    with capture_step(workspace, step) as outcome:
        capture_native(native)
        if manifest:
            write_manifest(geometry)
        outcome["ok"] = True
    root = geometry / "replay"
    pointer = json.loads((root / "manifest.json").read_text())
    assert pointer["status"] == "complete"
    directory = (root / pointer["manifest"]).parent
    recording = json.loads((directory / "manifest.json").read_text())
    assert recording["geometry_detail"] == ("shared_geometry" if snapshot else "physical_bounds")
    assert bool(recording.get("shared_geometry")) == snapshot
    assert native.ecc.replay_geometry.call_count == int(not snapshot)
    for frame in recording["frames"]:
        assert json.loads((directory / frame["path"]).read_text())["upsert"] == (
            {} if snapshot else scene
        )


def test_state_changes_and_clip_summaries(tmp_path):
    directory = tmp_path / "attempts/a"
    die = {"kind": "die", "bbox": [0, 0, 60, 80]}
    start = {"die": die, "a": instance(0), "b": instance(10)}
    moved = {**start, "a": instance(1)}
    scenes = [
        start,
        start,
        moved,
        start,
        {"die": die, "b": instance(10)},
        start,
        start,
        start,
        start,
    ]
    for i, scene in enumerate(scenes):
        domain = "native_input" if i == 0 else "native_committed" if i == 8 else "algorithm_state"
        atomic_json(
            directory / "capture" / f"{i}.json",
            {
                "sequence": i,
                "elapsed_ns": i,
                "state_domain": domain,
                "subflow": "place",
                "phase": "pre_optimizer_step" if i < 8 else "commit",
                "metrics": {"k": int(i >= 6)},
                "objects": scene,
            },
        )
    publish(tmp_path, "a", "placement", "placeopt", 10)
    frames = json.loads((directory / "manifest.json").read_text())["frames"]
    assert [(frame["clip_kind"], frame["clip_seconds"]) for frame in frames] == [
        ("hold", 0.35),
        ("hold", 0.0),
        ("motion", 0.5),
        ("motion", 0.5),
        ("reveal", 0.6),
        ("reveal", 0.6),
        ("hold", 0.5),
        ("hold", 0.0),
        ("hold", 0.25),
    ]
    states = [json.loads((directory / f["path"]).read_text()) for f in frames]
    assert states[2]["touched_add"] == ["a"]
    assert states[3]["restored_add"] == ["a"]
    assert states[4]["restored_remove"] == ["a"]
    assert states[4]["deleted_add"] == {"a": instance(0)}
    for delta in states[1:-1]:
        assert delta["incremental_state"]
        assert {"touched", "restored", "deleted"}.isdisjoint(delta)
    assert states[-1]["deleted"] == {"a": instance(0)}
    assert states[-1]["touched"] == ["a", "a#birth:1"]
    assert states[-1]["restored"] == []


def test_delta_clears_deleted_entry_when_key_returns_as_a_shape(tmp_path):
    directory = tmp_path / "attempts/a"
    capture = directory / "capture"
    sample(capture, 0, {"object": instance(0)})
    sample(capture, 1, {})
    wire = {"object": {"kind": "wire", "bbox": [0, 0, 10, 10]}}
    sample(capture, 2, wire)
    sample(capture, 3, wire, final=True)
    publish(tmp_path, "a", "placement", "ecc", 300)
    manifest = json.loads((directory / "manifest.json").read_text())
    payload = json.loads((directory / manifest["frames"][2]["path"]).read_text())
    assert payload["deleted_remove"] == ["object"]


@pytest.mark.parametrize("start", [None, "invalid"])
def test_capture_timing_hooks_tolerate_invalid_environment(tmp_path, monkeypatch, caplog, start):
    from chipcompiler.replay.capture import anchor_native_capture, capture_subflow

    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "50")
    if start is None:
        monkeypatch.delenv("ECC_REPLAY_START_NS", raising=False)
    else:
        monkeypatch.setenv("ECC_REPLAY_START_NS", start)
    capture_subflow("placement", "Success")
    assert anchor_native_capture() is None
    assert "ECC_REPLAY_OFFSET_NS" not in os.environ
    assert not (tmp_path / "subflows.jsonl").exists()
    assert "Cannot capture Replay subflow timing" in caplog.text
    assert "Cannot anchor native Replay timing" in caplog.text


def test_earlier_patch_is_applied_after_native_input(tmp_path):
    directory = tmp_path / "attempts/a"
    capture = directory / "capture"
    baseline = {"inst:a": instance(0), "inst:b": instance(30)}
    atomic_json(
        capture / "native-input.json",
        dict(
            sequence=0,
            elapsed_ns=250,
            phase="initial",
            subflow="place",
            state_domain="native_input",
            objects=baseline,
        ),
    )
    sample(capture, 1, {"inst:a": instance(20)}, scope="patch")
    sample(capture, 4, {"inst:a": instance(20)}, scope="patch", final=True)
    (capture / "4.json").rename(capture / "native-final.json")

    publish(tmp_path, "a", "placement", "placeopt", 400)
    manifest = json.loads((directory / "manifest.json").read_text())
    frames = manifest["frames"]
    assert [frame["elapsed_ns"] for frame in frames] == [250, 250, 400]
    assert manifest["capabilities"]["max_sample_gap_ns"] == 150
    initial, patch, final = (
        json.loads((directory / frame["path"]).read_text()) for frame in frames
    )
    assert initial["upsert"] == baseline
    assert patch["translate"] == {"inst:a": [20, 0]}
    assert final["touched"] == ["inst:a"]


def test_corrupt_kepler_event_is_skipped_and_sample_metrics_are_finite(tmp_path):
    directory = tmp_path / "attempts/a"
    capture = directory / "capture"
    capture.mkdir(parents=True)
    (capture / "kepler-broken.json").write_text("{", encoding="utf-8")
    (capture / "kepler-result.json").write_text(
        '{"sequence":0,"elapsed_ns":0,"phase":"result","subflow":"lec",'
        '"state_domain":"analysis_complete","objects":{},'
        '"metrics":{"coverage":[NaN, Infinity, 1e999, 2]}}',
        encoding="utf-8",
    )

    publish(tmp_path, "a", "lec", "kepler", 10)
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["frames"][0]["metrics"] == {"coverage": [None, None, None, 2]}
    assert len(manifest["unavailable"]) == 1
    assert manifest["unavailable"][0].startswith("kepler-broken.json:")


def test_result_capture_excludes_escaping_artifacts_and_oversized_maps(tmp_path):
    from chipcompiler.replay.results import MAX_RESULT_BYTES, collect_results

    workspace = tmp_path / "workspace"
    feature = workspace / "feature"
    category = feature / "density_map"
    category.mkdir(parents=True)
    (category / "layout.csv").write_text("1,2,3\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "layout.csv").touch()
    (outside / "qor_metrics.json").write_text('{"metrics":[{"id":"area","value":42}]}')
    (feature / "outside_map").symlink_to(outside, target_is_directory=True)
    (category / "external.csv").symlink_to(outside / "layout.csv")
    (category / "internal.csv").symlink_to(category / "layout.csv")
    with (category / "large.csv").open("wb") as stream:
        stream.truncate(MAX_RESULT_BYTES + 1)
    step = SimpleNamespace(
        name="placement",
        feature=SimpleNamespace(dir=feature),
        analysis=SimpleNamespace(qor_metrics=outside / "qor_metrics.json"),
    )
    attempt = workspace / "attempt"
    result = collect_results(step, attempt, 0, workspace)

    assert result["result_metrics"] == []
    assert list((attempt / result["maps"]).rglob("*.csv")) == [
        attempt / result["maps"] / "density_map/layout.csv"
    ]
    assert len(result["unavailable"]) == 5


def test_publish_cannot_replace_pointer_created_during_sealing(tmp_path, monkeypatch):
    from chipcompiler.replay import publish as replay_publish
    from chipcompiler.replay.storage import read_pointer, update_pointer

    directory = tmp_path / "attempts/old"
    sample(directory / "capture", 0, {"inst:a": instance(0)}, final=True)

    def create_newer(*args, **kwargs):
        update_pointer(tmp_path, {"attempt_id": "new", "status": "recording"})
        return update_pointer(*args, **kwargs)

    monkeypatch.setattr(replay_publish, "update_pointer", create_newer)
    publish(tmp_path, "old", "placement", "dreamplace", 10)

    assert read_pointer(tmp_path)["attempt_id"] == "new"
    assert not (directory / "capture").exists()


def test_failed_publication_releases_raw_capture_and_retains_reason(execution):
    workspace, step = execution
    workspace.parameters.data["replay"] = {"enabled": True}
    with capture_step(workspace, step) as outcome:
        capture = Path(os.environ["ECC_REPLAY_CAPTURE_DIR"])
        sample(capture, 0, {"inst:a": instance(0)})
        outcome["ok"] = True

    pointer = json.loads((step.output.geometry / "replay/manifest.json").read_text())
    assert pointer["status"] == "unavailable"
    assert "did not provide a committed final" in pointer["reason"]
    assert not capture.exists()
