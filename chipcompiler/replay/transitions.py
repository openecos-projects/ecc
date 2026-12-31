"""Prepare a semantic Replay delta, keeping the previous scene readable until commit."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .delta import translated_pins, translation_offset
from .identity import Identities

_REPLACED = {
    "instances": {"instance", "macro"},
    "macros": {"macro"},
    "access": {"access_point"},
    "routing": {
        "wire",
        "via",
        "guide",
        "route_patch",
        "access_point",
        "access_candidate",
        "route_congestion",
        "route_violation",
        "route_region",
    },
}


@dataclass
class InputBase:
    """State needed to reconstruct a partial scene from the frozen input anchor."""

    removed: set[str] = field(default_factory=set)
    routing_replaced: bool = False


@dataclass
class SceneTransition:
    upsert: dict[str, dict]
    removed: list[str]
    commit: Callable[[], dict[str, dict]]
    replace_routing: bool = False


def _validate_bbox(obj: dict) -> None:
    bbox = obj.get("bbox")
    if not isinstance(bbox, list) or len(bbox) != 4 or any(type(v) is not int for v in bbox):
        raise ValueError("Replay bounds must be four integer DBU coordinates")
    if bbox[2] < bbox[0] or bbox[3] < bbox[1]:
        raise ValueError("Replay bounds are inverted")


def validate_bboxes(values: Iterable[dict]) -> None:
    for obj in values:
        _validate_bbox(obj)


def _merge(old: dict | None, incoming: dict, *, scope: str | None = None) -> dict:
    merged = {**old, **incoming} if old is not None else incoming
    _validate_bbox(merged)
    if old is not None and "pins" in old and "pins" not in incoming:
        offset = translation_offset(old, merged)
        if (
            offset is None
            and scope == "placement_positions"
            and old.get("orient") == merged.get("orient")
        ):
            a, b = old["bbox"], merged["bbox"]
            offset = [b[0] - a[0], b[1] - a[1]]
        pins = merged.pop("pins")
        if offset is not None:
            merged["pins"] = translated_pins(pins, *offset)
    return merged


def _patch(
    objects: dict, incoming: dict, remove: set[str], identities: Identities
) -> SceneTransition:
    if "die" in objects and "die" not in remove:
        incoming.pop("die", None)
    validate_bboxes(incoming.values())
    gone = {k for k in remove if k in objects and k not in incoming}
    removed = list(gone) if len(gone) <= 1 else [k for k in objects if k in gone]

    # Updating an existing key keeps its slot; removing and reinserting moves it to
    # the end. Only multiple changed, surviving slots need a scene-order scan.
    changed, appended = {}, {}
    for key, value in incoming.items():
        if objects.get(key) != value:
            if key in objects and key not in remove:
                changed[key] = value
            else:
                appended[key] = value
    if len(changed) > 1:
        changed = {k: changed[k] for k in objects if k in changed}
    if changed:
        changed.update(appended)
    else:
        changed = appended

    def commit():
        identities.removed(removed)
        for key in remove:
            objects.pop(key, None)
        objects.update(incoming)
        return objects

    return SceneTransition(changed, removed, commit)


def apply_transition(
    objects: dict[str, dict],
    incoming: dict[str, dict],
    *,
    scope: str | None,
    remove_keys: Iterable[str],
    identities: Identities,
    input_base: InputBase | None = None,
) -> SceneTransition:
    incoming = identities.convert(incoming)
    remove = {identities.reference(k) for k in remove_keys}
    if scope in {"patch", "shared_geometry"}:
        transition = _patch(objects, incoming, remove, identities)
    elif scope == "placement_positions":
        merged_incoming = {
            k: _merge(objects.get(k), v, scope=scope)
            for k, v in incoming.items()
            if not (k == "die" and "die" in objects and "die" not in remove)
        }
        transition = _patch(objects, merged_incoming, remove, identities)
    else:
        transition = _replace(objects, incoming, remove, identities, scope)
    if input_base is not None:
        # The viewer owns the frozen baseline. A missing local key may still be live.
        transition.removed.extend(
            sorted(k for k in remove if k not in objects and k not in incoming)
        )
        if scope == "routing":
            # A checkpoint replays the scope clear, so retired process routes need
            # no individual tombstones. Keep explicit removals from other layers.
            input_base.removed.update(remove - incoming.keys())
            if not input_base.routing_replaced:
                # Clearing also discards routes unchanged since a previous patch.
                transition.upsert = incoming
                transition.replace_routing = input_base.routing_replaced = True
        else:
            input_base.removed.update(transition.removed)
        input_base.removed.difference_update(transition.upsert)
    return transition


def _replace(
    objects: dict, incoming: dict, remove: set[str], identities: Identities, scope: str | None
) -> SceneTransition:
    current = incoming
    if objects and scope in _REPLACED:
        replaced = _REPLACED[scope]
        current = {
            k: v
            for k, v in objects.items()
            if k not in remove
            and (
                v["kind"] not in replaced
                or (scope == "routing" and v.get("net_kind", "signal") != "signal")
            )
        }
        if "die" in current:
            incoming.pop("die", None)
    if scope in {"instances", "macros"}:
        for key, value in incoming.items():
            current[key] = _merge(objects.get(key), value)
    else:
        validate_bboxes(incoming.values())
        if current is not incoming:
            current.update(incoming)
    upsert = {k: v for k, v in current.items() if objects.get(k) != v} if objects else current
    removed = [k for k in objects if k not in current]

    def commit():
        identities.removed(removed)
        return current

    return SceneTransition(upsert, removed, commit)
