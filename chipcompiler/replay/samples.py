"""Two-pass Replay capture loading: order small headers, then consume one scene at a time."""

from dataclasses import dataclass
from pathlib import Path

from .storage import SampleIdentity, read_json, read_native_sample_header, sample_identity, within

_DEFER_BYTES = 1024 * 1024
_TIERS = {"native-input.json": 0, "native-final.json": 2, "native-analysis-final.json": 2}


def _split(sample: dict) -> tuple[dict, list]:
    objects = sample.pop("objects", None)
    remove = sample.pop("remove", [])
    if (
        not isinstance(objects, dict)
        or not isinstance(remove, list)
        or any(not isinstance(key, str) for key in remove)
    ):
        raise ValueError("Invalid Replay objects or removals")
    return objects, remove


@dataclass
class LoadedSample:
    filename: str
    meta: dict
    objects: dict | None = None
    remove: list[str] | None = None
    deferred_path: Path | None = None
    objects_only: bool = False
    expected_identity: SampleIdentity | None = None
    has_objects: bool = False

    @classmethod
    def load(cls, path: Path) -> "LoadedSample":
        defer = path.stat().st_size >= _DEFER_BYTES
        header = (
            read_native_sample_header(path)
            if defer and not path.name.startswith("kepler-")
            else None
        )
        meta = header[0] if header is not None else read_json(path, optional_floats=True)
        identity = sample_identity(meta)
        if header is not None:
            has_objects = header[1]
        else:
            objects, remove = _split(meta)
            if "objects_file" in meta:
                filename = meta.pop("objects_file")
                has_objects = meta.pop("has_objects", None)
                if (
                    path.name not in {"native-input.json", "native-final.json"}
                    or filename != path.with_suffix(".objects.raw").name
                    or objects
                    or type(has_objects) is not bool
                ):
                    raise ValueError("Invalid native Replay envelope")
                return cls(
                    path.name,
                    meta,
                    remove=remove,
                    deferred_path=path.parent / filename,
                    objects_only=True,
                    has_objects=has_objects,
                )
            has_objects = bool(objects)
            if not defer:
                return cls(path.name, meta, objects, remove, has_objects=has_objects)
        return cls(
            path.name,
            meta,
            deferred_path=path,
            expected_identity=identity,
            has_objects=has_objects,
        )

    def geometry_reference(self, sequence: int, last: int) -> str | None:
        """Only empty, native endpoint envelopes can stand in for a complete scene."""
        ref = self.meta.get("geometry_ref")
        if self.meta.get("scope") != "geometry_ref" and ref is None:
            return None
        if (
            self.meta.get("scope") != "geometry_ref"
            or self.has_objects
            or self.remove
            or self.deferred_path is not None
            or not (
                (ref == "input" and sequence == 0 and self.meta["state_domain"] == "native_input")
                or (
                    ref == "final"
                    and sequence == last
                    and self.meta["state_domain"] == "native_committed"
                )
            )
        ):
            raise ValueError("Invalid Replay geometry reference")
        return ref

    def consume(self) -> tuple[dict, list]:
        """Return authoritative data without retaining large scenes in the sorted list."""
        path = self.deferred_path
        if path is None:
            objects, self.objects = self.objects, None
            return objects or {}, self.remove or []
        if self.objects_only:
            if path.is_symlink():
                raise ValueError("Native Replay payload is a symlink")
            try:
                objects = read_json(within(path.parent, path))
            except OSError as error:
                raise ValueError(f"Cannot read native Replay payload: {path.name}") from error
            if not isinstance(objects, dict) or (objects and not self.has_objects):
                raise ValueError("Invalid native Replay objects")
            return objects, self.remove or []
        full = read_json(path, optional_floats=True)
        if sample_identity(full) != self.expected_identity:
            raise ValueError("Replay sample changed after indexing")
        objects, remove = _split(full)
        if bool(objects) != self.has_objects:
            raise ValueError("Replay objects changed after indexing")
        # Keep normalized timing and any synthesized analysis-completion fields.
        for key in ("metrics", "iteration", "logical", "producer"):
            if key in full:
                self.meta[key] = full[key]
            else:
                self.meta.pop(key, None)
        return objects, remove


def load_samples(directory: Path, unavailable: list[str]) -> list[LoadedSample]:
    samples = []
    for path in directory.glob("*.json"):
        try:
            samples.append(LoadedSample.load(path))
        except (OSError, ValueError, KeyError, TypeError) as error:
            if not path.name.startswith("kepler-"):
                raise
            unavailable.append(f"{path.name}: {error}")
    latest = max((max(0, s.meta["elapsed_ns"]) for s in samples), default=0)
    for sample in samples:
        elapsed = max(0, sample.meta["elapsed_ns"])
        sample.meta["elapsed_ns"] = latest if _TIERS.get(sample.filename) == 2 else elapsed
    samples.sort(
        key=lambda s: (
            _TIERS.get(s.filename, 1),
            s.meta["elapsed_ns"],
            s.meta["sequence"],
            s.filename,
        )
    )
    elapsed = 0
    for sample in samples:
        elapsed = max(elapsed, sample.meta["elapsed_ns"])
        sample.meta["elapsed_ns"] = elapsed
    return samples
