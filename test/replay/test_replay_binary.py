"""ERB1 producer contract and fixtures for chip-viewer-native's seek parity test."""

import gzip
import hashlib
import json

import pytest

from chipcompiler.replay.binary_frame import decode_binary_delta, encode_binary_delta
from chipcompiler.replay.delta import write_frame_with_size
from chipcompiler.replay.grids import canonical_shape_key, extract_regular_grids
from chipcompiler.replay.publish import publish
from chipcompiler.replay.storage import atomic_json


def geometry(kind, x=0, **fields):
    return {"kind": kind, "bbox": [x, 0, x + 5, 10], **fields}


def rich_geometry():
    objects = {}
    for kind in ("track_grid", "row", "gcell_grid"):
        for i in range(12):
            x = i * 24
            obj: dict = dict(kind=kind, name="", layer="金属", bbox=[0, x, 100, x + 2])
            if kind == "track_grid":
                obj.update(
                    bbox=[-1, x - 1, 101, x + 1], segment=dict(begin=[0, x], end=[100, x], width=2)
                )
            elif kind == "gcell_grid":
                obj["bbox"] = [x, 0, x + 2, 100]
            objects[canonical_shape_key(obj)] = obj
    for kind in ("wire", "pdn", "route_congestion", "route_violation", "via"):
        for i, net in enumerate([None, "signal", "power", "pin", "custom:value"]):
            obj = geometry(kind, i, layer="M1", overflow=i + 0.125, active=False)
            if net is not None:
                obj["net_kind"] = net
            objects[canonical_shape_key(obj)] = obj
    for key, kind in (("inst:a", "instance"), ("inst:b", "instance"), ("inst:m", "macro")):
        objects[key] = geometry(
            kind,
            name=key[-1],
            orient="N",
            master="BUF",
            placed=True,
            pins={"A": {"position": [1, 2], "net": "clk"}},
        )
    objects.update(die=geometry("die"), core=geometry("core"))
    return objects


def frame(objects):
    return dict(
        upsert=objects,
        sequence=7,
        base_revision=6,
        checkpoint=True,
        base_checkpoint=0,
        remove=[],
        translate={},
        touched=[],
        restored=[],
        deleted={},
    )


def edge_columns():
    keys = [
        "g:wire:sub:0123456789abcdef:4294967295",
        "g:wire:sub:0123456789abcdef:4294967296",
        "g:wire:sub:0123456789abcdef:00",
        "g:wire:sub:0123456789abcdef:１",
        "g::0123456789abcdef:0",
        "g:wire:sub:0123456789ABCDEf:0",
        "explicit",
    ]
    attrs = [
        {"net_kind": ""},
        {"net_kind": None},
        {"orient": None},
        {"segment": None},
        {"placed": 1},
        {"pins": {}, "custom": "轨"},
        {"segment": {"begin": [1, 2], "end": [3, 4], "width": 5}},
    ]
    objects = {key: geometry("wire:sub", i, **attrs[i]) for i, key in enumerate(keys)}
    for i, x in enumerate([-(2**63), -1, 2**63 - 1, -1, -(2**63), 1]):
        objects[f"jump:{i}"] = dict(kind="via", bbox=[x, i, x, i], layer="")
    objects["empty"] = geometry("via", name="", master="")
    return {**frame(objects), "remove": keys, "touched": keys[::-1]}


@pytest.mark.parametrize(
    "payload, expected",
    [
        (
            frame(rich_geometry()),
            "8e12569789dd5b649df354ee57d229b61c51f0ec978a753042cac13142172910",
        ),
        (edge_columns(), "2786d2288f317645c9f7181fa0c7b504e8ac159355bb636d40fc7393b7ecd83b"),
    ],
)
def test_erb1_reference_bytes(payload, expected):
    # Golden digests of the uncompressed v1 encoder at 24aae673b.
    raw = encode_binary_delta(payload)
    assert hashlib.sha256(raw).hexdigest() == expected
    assert decode_binary_delta(raw) == payload


def test_chunk_boundary_reference_bytes():
    objects = {str(i): geometry("wire", -i, layer="M2") for i in range(16385)}
    raw = encode_binary_delta(frame(objects))
    assert (
        hashlib.sha256(raw).hexdigest()
        == "b7b736e90e3266ad187e0eff51bd9b335d76e81f67f20629f0b823b3d62f64eb"
    )
    assert decode_binary_delta(raw) == frame(objects)


def test_grids_and_outliers():
    objects = rich_geometry()
    obj = geometry("row", layer="M9", custom=42)
    objects[canonical_shape_key(obj)] = obj
    objects["noncanonical"] = next(iter(objects.values()))
    grids, left = extract_regular_grids(objects)
    assert sorted(g["count"] for g in grids) == [12] * 3
    assert obj in left.values() and "noncanonical" in left
    payload = frame(objects)
    assert decode_binary_delta(encode_binary_delta(payload)) == payload


def test_mixed_columns_and_incremental_state():
    objects = {}
    for i, (key, x) in enumerate(
        [
            ("g:wire:0123456789abcdef:7", -(2**63)),
            ("inst:test", 2**63 - 10),
            ("halo:test", 0),
            ("wire", 1),
            ("explicit", 2),
        ]
    ):
        objects[key] = geometry(
            "wire",
            x,
            name="test",
            orient=[None, 2, "R0", 3, "N"][i],
            placed=bool(i % 2),
            net_kind=["signal", "power", "pin", "custom", None][i],
        )
    objects["g:via:0000000000000010:4294967295"] = geometry("via", 2**48)
    keys = list(objects)
    payload = dict(
        upsert=objects,
        sequence=8,
        base_revision=7,
        base_checkpoint=None,
        checkpoint=False,
        remove=keys,
        translate={"inst:a": [-(2**63), 2**63 - 1]},
        incremental_state=True,
        touched_add=keys,
        deleted_remove=keys,
        restored_add=keys,
        restored_remove=keys,
        deleted_add={"gone": geometry("instance")},
    )
    raw = encode_binary_delta(payload)
    assert decode_binary_delta(raw) == payload
    assert (
        hashlib.sha256(raw).hexdigest()
        == "0c304e9daab3a4fdfa661f628dffe6f9fcc37b774daee5ed2fdbc58ce6a278d8"
    )
    assert keys[0].encode() not in raw


def test_full_width_bbox_json_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_REPLAY_BINARY_MIN_OBJECTS", "0")
    payload = frame({"die": {"kind": "die", "bbox": [-(2**63), 0, 2**63 - 1, 1]}})
    path, encoding, _ = write_frame_with_size(tmp_path, "test.json", payload)
    assert encoding == "json+base"
    assert json.loads((tmp_path / path).read_bytes()) == payload


def publish_samples(root, snapshots):
    for i, (objects, scope, remove) in enumerate(snapshots):
        final = i == len(snapshots) - 1
        atomic_json(
            root / f"attempts/a/capture/{i}.json",
            dict(
                sequence=i,
                elapsed_ns=i * 100,
                phase="writeback" if final else "iteration",
                subflow="routing",
                state_domain="native_committed" if final else "algorithm_state",
                scope=scope,
                objects=objects,
                remove=remove,
            ),
        )
    publish(root, "a", "routing", "ecc", len(snapshots) * 100)
    directory = root / "attempts/a"
    return json.loads((directory / "manifest.json").read_bytes())["frames"]


def test_publish_seek_parity_fixture(tmp_path, monkeypatch):
    baseline = rich_geometry()
    moved = geometry(
        "instance",
        10,
        name="a",
        orient="N",
        master="BUF",
        placed=True,
        pins={"A": {"position": [11, 2], "net": "clk"}},
    )
    samples = [
        (baseline, None, []),
        ({"inst:a": moved}, "patch", ["inst:b"]),
        ({"inst:a": baseline["inst:a"]}, "patch", []),
    ]
    frames = {}
    for label, threshold in [("json", 100000), ("bin", 0)]:
        monkeypatch.setenv("ECC_REPLAY_BINARY_MIN_OBJECTS", str(threshold))
        entries = publish_samples(tmp_path / label, samples)
        frames[label] = []
        for entry in entries:
            raw = (tmp_path / label / "attempts/a" / entry["path"]).read_bytes()
            frames[label].append(
                json.loads(raw) if label == "json" else decode_binary_delta(gzip.decompress(raw))
            )
    assert frames["bin"] == frames["json"]
    assert frames["bin"][1]["translate"] == {"inst:a": [10, 0]}
    assert frames["bin"][2]["base_checkpoint"] == 0


def test_routing_checkpoint_budget_and_base_reuse(tmp_path):
    baseline = {f"g:via:{i:016x}:0": geometry("via", i, net_kind="power") for i in range(11000)}
    wires = {f"g:wire:{i:016x}:0": geometry("wire", i) for i in range(12000)}
    baseline["inst:memory"] = geometry(
        "instance", name="memory", pins={"A": {"net": "a" * 3_000_000}}
    )
    samples = [(baseline, None, []), (wires, "routing", [])]
    for iteration in range(5):
        route = {key: {**obj, "demand": iteration} for key, obj in wires.items()}
        samples.append((route, "routing", []))
    entries = publish_samples(tmp_path, samples)
    assert entries[-1]["encoding"] == "gzip+bin+base"
    assert all(not e["checkpoint"] for e in entries[1:-1])
    assert entries[-1]["object_count"] == 23001
    final = decode_binary_delta(
        gzip.decompress((tmp_path / "attempts/a" / entries[-1]["path"]).read_bytes())
    )
    assert final["base_checkpoint"] == 0 and final["upsert"] == samples[-1][0]
