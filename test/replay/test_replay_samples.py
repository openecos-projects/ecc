"""Native staging must neither parse large scenes eagerly nor trust them at publication."""

import gzip
import json
from unittest.mock import Mock

import pytest

from chipcompiler.replay import samples
from chipcompiler.replay.capture import capture_native
from chipcompiler.replay.publish import publish
from chipcompiler.replay.samples import LoadedSample, load_samples
from chipcompiler.replay.storage import atomic_json, read_json, read_native_sample_header

MIB = 1024 * 1024
CELL = {"kind": "instance", "bbox": [0, 0, 10, 20]}


@pytest.fixture
def capture(tmp_path, monkeypatch):
    directory = tmp_path / "attempts/a/capture"
    directory.mkdir(parents=True)
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(directory))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.delenv("ECC_REPLAY_SHARED_GEOMETRY", raising=False)
    return directory


def native(raw):
    module = Mock()
    module.ecc.replay_geometry.return_value = raw
    return module


def event(**fields):
    return {
        "sequence": 4,
        "elapsed_ns": 10,
        "producer": "ecc-tools-42",
        "phase": "iteration",
        "subflow": "routing",
        "state_domain": "algorithm_state",
        "scope": "patch",
        "objects": {},
        **fields,
    }


def compact(sample):
    return json.dumps(sample, sort_keys=True, separators=(",", ":")).encode()


def test_shared_and_force_full_round_trip(capture, tmp_path, monkeypatch):
    scene = {"inst:芯片🧩": CELL}
    raw = json.dumps(scene, ensure_ascii=False, indent=2)
    module = native(raw)
    monkeypatch.setenv("ECC_REPLAY_SHARED_GEOMETRY", "1")
    capture_native(module)
    module.ecc.replay_geometry.assert_not_called()
    assert list(capture.iterdir()) == [capture / "native-input.json"]
    assert read_json(capture / "native-input.json")["scope"] == "shared_geometry"
    capture_native(module, force_full=True)
    capture_native(module, final=True, force_full=True)
    for stem in ("native-input", "native-final"):
        envelope = read_json(capture / f"{stem}.json")
        assert "scope" not in envelope and envelope["objects"] == {} and envelope["has_objects"]
        assert envelope["objects_file"] == f"{stem}.objects.raw"
        assert (capture / envelope["objects_file"]).read_bytes() == raw.encode()
    publish(tmp_path, "a", "placement", "ecc", 20)
    for frame in read_json(capture.parent / "manifest.json")["frames"]:
        assert read_json(capture.parent / frame["path"])["upsert"] == scene
    assert not capture.exists()


@pytest.mark.parametrize(
    "raw",
    [
        '{},"objects":{}',
        '{"a":}',
        '{"a":null}',
        '{"a":{"kind":"instance"}}',
        "[]",
        "null",
        '{"a":NaN}',
        '{"a":Infinity}',
        '{"a":-Infinity}',
        '{"a":1e999}',
        '{"a": {"bbox": [0,1,2,3],"power": NaN}}',
    ],
)
def test_bad_native_json_is_isolated_until_strict_pass_two(tmp_path, capture, raw):
    atomic_json(capture / "earlier.json", event(state_domain="native_committed"))
    capture_native(native(raw), final=True)
    envelope = read_json(capture / "native-final.json")
    assert envelope["state_domain"] == "native_committed" and envelope["objects"] == {}
    assert (capture / envelope["objects_file"]).read_text() == raw
    with pytest.raises(ValueError):
        publish(tmp_path, "a", "filler", "ecc", 20)
    assert not (capture.parent / "manifest.json").exists()
    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.parametrize("failure", ["type", "write", "envelope"])
def test_native_failure_marker_prevents_earlier_commit(tmp_path, capture, monkeypatch, failure):
    atomic_json(capture / "earlier.json", event(state_domain="native_committed"))
    if failure == "write":
        monkeypatch.setattr(
            "chipcompiler.replay.capture.write_bytes_atomic", Mock(side_effect=OSError)
        )
    elif failure == "envelope":
        (capture / "native-final.json").mkdir()
    capture_native(native(b"{}" if failure == "type" else "{}"), final=True)
    with pytest.raises(ValueError, match="native Replay capture failed"):
        publish(tmp_path, "a", "filler", "ecc", 20)
    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.parametrize("failure", ["missing", "link", "escape", "absolute", "inline"])
def test_payload_must_be_an_independent_sibling(capture, tmp_path, failure):
    capture_native(native("{}"), final=True)
    path = capture / "native-final.json"
    envelope = read_json(path)
    payload = capture / envelope["objects_file"]
    payload.unlink()
    other = capture / "other.raw"
    other.write_text("{}")
    if failure == "link":
        payload.symlink_to(other)
    if failure == "escape":
        envelope["objects_file"] = "../other.raw"
    if failure == "absolute":
        envelope["objects_file"] = str(other)
    if failure == "inline":
        envelope["objects"] = {"inst:a": CELL}
    atomic_json(path, envelope)
    with pytest.raises(ValueError):
        publish(tmp_path, "a", "placement", "ecc", 20)


@pytest.mark.parametrize("with_remove", [False, True])
def test_compact_native_header_and_nested_objects(tmp_path, with_remove):
    path = tmp_path / "ecc-tools-42.json"
    meta = event(metrics={"area": 7}, iteration=3, logical={"cells": 2})
    del meta["objects"]
    objects = {"a": {**CELL, "nested": {"objects": {}, "phase": "not the header"}}}
    sample: dict = dict(meta, objects=objects)
    if with_remove:
        sample["remove"] = ["inst:a[32]", "inst:b"]
    path.write_bytes(compact(sample))
    assert read_native_sample_header(path) == (meta, True)
    path.write_bytes(compact(dict(sample, objects={})).replace(b'"objects":{}', b'"objects":{ \t}'))
    assert read_native_sample_header(path) == (meta, False)


@pytest.mark.parametrize(
    "bad",
    [
        "gzip",
        "reordered",
        "whitespace",
        "truncated",
        "nested",
        "producer",
        "keys",
        "metadata",
        "prefix",
        "array",
        "kepler",
        "type",
    ],
)
def test_ambiguous_layouts_do_not_use_header(tmp_path, bad):
    path = tmp_path / "ecc-tools-42.json"
    sample = event(objects={"a": CELL}, remove=["old"])
    raw = compact(sample)
    match bad:
        case "gzip":
            raw = gzip.compress(raw)
        case "reordered":
            raw = json.dumps(sample, separators=(",", ":")).encode()
        case "whitespace":
            raw = json.dumps(sample, sort_keys=True).encode()
        case "truncated":
            raw = raw[:-1]
        case "nested":
            raw = compact(dict(sample, metrics={"a": 1, "objects": {}, "phase": "fake"}))
        case "producer":
            raw = compact(dict(sample, producer="other"))
        case "keys":
            raw = compact(dict(sample, other=1))
        case "metadata":
            raw = compact(dict(sample, phase="x" * (256 * 1024)))
        case "prefix":
            raw = compact(dict(sample, metrics={"x": "x" * 65536}))
        case "array":
            raw = compact(dict(sample, removed_metadata=[2]))
        case "kepler":
            path = tmp_path / "kepler-42.json"
        case "type":
            raw = compact(dict(sample, sequence=True))
    path.write_bytes(raw)
    assert read_native_sample_header(path) is None


@pytest.mark.parametrize("size", [MIB - 1, MIB, MIB + 1])
def test_threshold_parses_large_native_samples_only_once(tmp_path, monkeypatch, size):
    path = tmp_path / "ecc-tools-42.json"
    sample = event(objects={"a": dict(CELL, name="")})
    sample["objects"]["a"]["name"] = "x" * (size - len(compact(sample)))
    path.write_bytes(compact(sample))
    parse = Mock(wraps=read_json)
    monkeypatch.setattr(samples, "read_json", parse)
    loaded = LoadedSample.load(path)
    assert parse.call_count == int(size < MIB)
    assert loaded.consume() == (sample["objects"], [])
    parse.assert_called_once_with(path, optional_floats=True)


@pytest.mark.parametrize("filename", ["native-input.json", "ecc-tools-42.json", "kepler-42.json"])
def test_large_fallback_and_corrupt_kepler(tmp_path, filename):
    path = tmp_path / filename
    sample = event(objects={"a": dict(CELL, name="z" * MIB)}, remove=["b"])
    path.write_text(json.dumps(sample))
    (tmp_path / "kepler-broken.json").write_bytes(b"{" + b" " * MIB)
    unavailable = []
    (loaded,) = load_samples(tmp_path, unavailable)
    assert loaded.deferred_path == path and loaded.objects is None
    assert loaded.consume() == (sample["objects"], ["b"])
    assert len(unavailable) == 1 and unavailable[0].startswith("kepler-broken.json:")
    path.write_bytes(gzip.compress(compact(sample)))
    assert LoadedSample.load(path).consume() == (sample["objects"], ["b"])


def test_removal_only_pass_two_restores_metadata_and_normalized_time(capture, tmp_path):
    path = capture / "ecc-tools-42.json"
    atomic_json(
        capture / "native-input.json",
        event(elapsed_ns=30, state_domain="native_input", objects={"a": CELL, "b": CELL}),
    )
    sample = event(remove=["x" * MIB, "a"], metrics={"area": 2}, iteration=3, logical={"g": 4})
    path.write_bytes(compact(sample))
    atomic_json(capture / "native-final.json", event(state_domain="native_committed"))
    loaded = LoadedSample.load(path)
    assert loaded.remove is None and not loaded.has_objects
    publish(tmp_path, "a", "routing", "ecc", 40)
    frame = read_json(capture.parent / "manifest.json")["frames"][1]
    assert frame["elapsed_ns"] == 30
    assert {key: frame[key] for key in ("metrics", "iteration", "logical")} == {
        "metrics": {"area": 2},
        "iteration": 3,
        "logical": {"g": 4},
    }
    assert read_json(capture.parent / frame["path"])["remove"] == ["a"]


@pytest.mark.parametrize(
    "change",
    [
        dict(elapsed_ns=11),
        dict(sequence=3),
        dict(phase="other"),
        dict(subflow="other"),
        dict(state_domain="native_committed"),
        dict(scope="full"),
        dict(objects=[]),
        dict(remove={}),
        dict(remove=[None]),
        dict(objects={"a": CELL}),
    ],
)
def test_pass_two_revalidates_deferred_samples(tmp_path, change):
    path = tmp_path / "ecc-tools-42.json"
    path.write_bytes(compact(event(remove=["x" * MIB])))
    loaded = LoadedSample.load(path)
    path.write_bytes(compact(event(**change)))
    with pytest.raises(ValueError):
        loaded.consume()


def test_pass_two_reads_authoritative_removals_and_optional_fields(tmp_path):
    path = tmp_path / "ecc-tools-42.json"
    path.write_bytes(compact(event(remove=["x" * MIB], metrics={"old": 1})))
    loaded = LoadedSample.load(path)
    update = event(remove=["b"], metrics={"new": 1}, logical={"a": 1}, iteration=2)
    path.write_bytes(compact(update))
    assert loaded.consume() == ({}, ["b"])
    assert loaded.meta == {k: v for k, v in update.items() if k not in {"objects", "remove"}}
