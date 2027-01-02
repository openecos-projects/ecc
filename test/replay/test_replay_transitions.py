"""Compare incremental scene edits with the original copy/filter/update semantics."""

from copy import deepcopy
from random import Random

import pytest

from chipcompiler.replay.delta import classify_clip, reveal_group, translations
from chipcompiler.replay.identity import Identities
from chipcompiler.replay.publish import publish
from chipcompiler.replay.storage import atomic_json, read_json
from chipcompiler.replay.transitions import apply_transition


def shape(x, kind="instance", **attrs):
    return dict(kind=kind, bbox=[x, 0, x + 10, 10], **attrs)


def reference_patch(scene, incoming, removals, identities):
    incoming = identities.convert(incoming)
    current = scene.copy()
    for key in removals:
        current.pop(identities.reference(key), None)
    for key, value in incoming.items():
        if key != "die" or key not in current:
            current[key] = value
    upsert = {k: v for k, v in current.items() if scene.get(k) != v}
    removed = [k for k in scene if k not in current]
    identities.removed(removed)
    return current, upsert, removed


@pytest.mark.parametrize("scope", ["patch", "shared_geometry"])
def test_patch_differential_with_lifetimes_and_order(scope):
    rng = Random(298)
    keys = ["a", "b", "c", "d", "die", "long" * 50, "z"]
    expected_ids, ids = Identities(), Identities()
    expected, scene = {}, {}
    edits = [
        ({k: shape(i) for i, k in enumerate("abcd")}, []),
        ({"c": shape(4)}, ["c", "a", "c", "missing"]),
        ({"d": shape(8), "b": shape(9), "a": shape(10)}, ["a"]),
        ({"new": shape(2), "c": shape(5)}, ["a", "b", "d", "a"]),
        ({"b": shape(3, "wire"), "die": shape(0, "die")}, ["z"]),
    ]
    for _ in range(150):
        incoming = {
            k: shape(rng.randrange(5), "die" if k == "die" else rng.choice(["instance", "wire"]))
            for k in rng.sample(keys, rng.randrange(7))
        }
        edits.append((incoming, rng.choices(keys, k=rng.randrange(8))))
    for incoming, removals in edits:
        previous = deepcopy(scene)
        expected, upsert, removed = reference_patch(expected, incoming, removals, expected_ids)
        delta = apply_transition(scene, incoming, scope=scope, remove_keys=removals, identities=ids)
        assert list(scene.items()) == list(previous.items())
        assert (list(delta.upsert.items()), delta.removed) == (list(upsert.items()), removed)
        assert delta.commit() is scene
        assert list(scene.items()) == list(expected.items())
        assert (ids.active, ids.births) == (expected_ids.active, expected_ids.births)


@pytest.mark.parametrize(
    "scope", ["instances", "macros", "access", "routing", "patch", "shared_geometry"]
)
def test_scoped_die_is_ignored_unless_explicitly_removed(scope):
    original = shape(0, "die")
    scene = {"die": original}
    delta = apply_transition(
        scene,
        {"die": dict(kind="die", bbox=[False])},
        scope=scope,
        remove_keys=[],
        identities=Identities(),
    )
    assert delta.upsert == {} and delta.commit() == {"die": original}
    replacement = {"die": shape(10, "die")}
    delta = apply_transition(
        scene, replacement, scope=scope, remove_keys=["die"], identities=Identities()
    )
    assert (delta.removed, delta.upsert, delta.commit()) == ([], replacement, replacement)


@pytest.mark.parametrize("scope, kind", [("instances", "instance"), ("macros", "macro")])
def test_partial_merge_inherits_bounds_and_does_not_mutate_baseline(scope, kind):
    pins = {"a": {"position": [1, 2]}}
    scene = {"k": shape(0, kind, pins=pins)}
    baseline = deepcopy(scene)
    ids = Identities()
    delta = apply_transition(
        scene, {"k": {"kind": kind, "placed": True}}, scope=scope, remove_keys=[], identities=ids
    )
    assert delta.commit() == {"k": shape(0, kind, pins=pins, placed=True)}
    moved = apply_transition(
        scene, {"k": shape(4, kind)}, scope=scope, remove_keys=[], identities=ids
    )
    assert moved.commit() == {"k": shape(4, kind, pins={"a": {"position": [5, 2]}})}
    assert scene == baseline


@pytest.mark.parametrize("scope", [None, "full", "patch", "instances", "routing"])
@pytest.mark.parametrize(
    "bounds", [[1, 2, 0, 4], [0, 0, 1, False], [1, 2, 3], [0.1, 1, 2, 3], None]
)
def test_invalid_effective_bbox_rejected_before_scene_mutation(scope, bounds):
    scene = {"a": shape(0), "b": shape(1, pins={})}
    with pytest.raises(ValueError, match="Replay bounds"):
        apply_transition(
            scene,
            {"b": {"kind": "instance", "bbox": bounds}},
            scope=scope,
            remove_keys=["a"],
            identities=Identities(),
        )
    assert scene == {"a": shape(0), "b": shape(1, pins={})}


def test_insert_and_single_removal_do_not_scan_scene_or_validate_old_bounds():
    class NoScan(dict):
        def __iter__(self):
            raise AssertionError("scanned scene")

        items = values = copy = __iter__

    scene = NoScan(old={}, keep={})
    delta = apply_transition(
        scene,
        {"new": shape(2)},
        scope="patch",
        remove_keys=["old", "bogus"],
        identities=Identities(),
    )
    assert delta.removed == ["old"]
    assert delta.commit() == {"keep": {}, "new": shape(2)}


def test_previous_state_motion_deleted_restored_and_rebased_checkpoint(tmp_path):
    directory = tmp_path / "attempts/a"
    start = {"die": {"kind": "die", "bbox": [0, 0, 60, 80]}, **{k: shape(0) for k in "abcdefg"}}
    edits = [
        (start, []),
        ({"a": shape(1)}, []),
        ({"a": shape(0)}, []),
        ({"c": shape(3)}, ["c", "b", "b", "missing"]),
        ({"b": shape(5, "wire")}, []),
        ({}, ["c"]),
        ({}, []),
    ]
    for i, (incoming, remove) in enumerate(edits):
        atomic_json(
            directory / f"capture/{i}.json",
            dict(
                sequence=i,
                elapsed_ns=i,
                phase="pre_optimizer_step",
                subflow="place",
                state_domain="native_committed" if i == len(edits) - 1 else "algorithm_state",
                scope="patch",
                objects=incoming,
                remove=remove,
            ),
        )
    publish(tmp_path, "a", "placement", "ecc", 10)
    frames = read_json(directory / "manifest.json")["frames"]
    states = [read_json(directory / f["path"]) for f in frames]
    assert [f["object_count"] for f in frames] == [8, 8, 8, 7, 8, 7, 7]
    assert (frames[1]["clip_kind"], frames[1]["clip_seconds"]) == ("motion", 0.5)
    assert states[1]["translate"] == {"a": [1, 0]}
    assert states[2]["restored_add"] == ["a"]
    assert states[3]["deleted_add"] == {"b": shape(0)}
    assert states[3]["translate"] == {"c": [3, 0]}
    assert states[4]["deleted_remove"] == ["b"]
    assert states[-1] == dict(
        sequence=6,
        base_revision=5,
        checkpoint=True,
        base_checkpoint=0,
        upsert={"b": shape(5, "wire")},
        translate={},
        remove=["c"],
        touched=["a", "b", "c"],
        restored=["a"],
        deleted={"c": shape(3)},
    )


def test_layer_suffix_and_clip_grouping_preserve_viewer_rules():
    layers = ["M10", "M002", "M９", "M4294967299", "M9\n"]
    for layer, number in zip(layers, [10, 2, *([2**32 - 1] * 3)], strict=True):
        assert reveal_group(shape(1, "wire", layer=layer)) == (7, number, f"wire · {layer}")
    shapes = {
        "a": shape(0, "via", layer="M1"),
        "b": shape(1, "via", layer="M1"),
        "c": shape(0, master="A"),
        "d": shape(0, master="B"),
        "e": shape(0, "route_region"),
    }
    assert classify_clip(None, {"state_domain": "algorithm_state"}, {}, shapes, []) == (
        "reveal",
        2.3,
    )
    assert translations({"a": shape(0)}, shapes) == (shapes, {})
