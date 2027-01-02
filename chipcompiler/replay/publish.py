"""Validate stable tool samples and publish indexed replay deltas."""

import json
import shutil
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME
from chipcompiler.data.types import SkippableStepEnum, StepEnum, inserted_step_kind
from chipcompiler.replay.artifacts import manifest_object_count
from chipcompiler.replay.identity import Identities, canonical_instance
from chipcompiler.replay.samples import LoadedSample, load_samples
from chipcompiler.replay.storage import atomic_json, sanitize_floats, update_pointer

REPORT_ONLY = {StepEnum.SYNTHESIS, StepEnum.LEC, SkippableStepEnum.POST_ROUTE_LEC}
UNCHANGED_LAYOUT = {
    StepEnum.HARDEN,
    StepEnum.POWER_ANALYSIS,
    StepEnum.EMIR,
    StepEnum.RCX,
    StepEnum.STA,
    StepEnum.ANTENNA_CHECK,
    StepEnum.LVS,
    StepEnum.DRC,
}


def _reference_frame(directory, frame, ref, results, touched, deleted, restored):
    """Write a seek anchor without interpreting the empty envelope as a deletion."""
    is_input = ref == "input"
    bundle = "input_geometry" if is_input else "shared_geometry"
    if not results.get(bundle):
        raise ValueError(f"Replay {ref} reference requires {bundle}")
    root = directory / "input_geometry" if is_input else directory.parents[2]
    sequence = frame["sequence"]
    atomic_json(
        directory / frame["path"],
        {
            "sequence": sequence,
            "base_revision": sequence - 1,
            "checkpoint": True,
            "base_checkpoint": None,
            "upsert": {},
            "translate": {},
            "remove": [],
            "touched": sorted({canonical_instance(k) for k in touched}),
            "deleted": {canonical_instance(k): v for k, v in deleted.items()},
            "restored": sorted({canonical_instance(k) for k in restored}),
        },
    )
    return {
        **frame,
        "geometry_ref": ref,
        "encoding": "json+geometry_ref",
        "object_count": manifest_object_count(root / GEOMETRY_MANIFEST_FILENAME),
        "checkpoint": True,
    }


def publish(
    root: Path,
    attempt: str,
    step: str,
    tool: str,
    duration_ns: int,
    *,
    results: dict | None = None,
    started_unix_ns: int = 0,
    defer_completion: bool = False,
) -> None:
    """Convert real tool samples to reversible semantic diffs and seek checkpoints."""
    step_kind = inserted_step_kind(step) or step
    directory = root / "attempts" / attempt
    if (directory / "capture" / "error.json").exists():
        raise ValueError("native Replay capture failed; see tool log")
    from chipcompiler.replay.delta import (
        classify_clip,
        translations,
        write_frame_with_size,
    )
    from chipcompiler.replay.logic import collect_logical
    from chipcompiler.replay.transitions import InputBase, apply_transition

    collect_logical(directory)
    capture_dir = directory / "capture"
    unavailable = list((results or {}).get("unavailable", []))
    samples = load_samples(capture_dir, unavailable)
    timing_path = capture_dir / "subflows.jsonl"
    events = []
    if timing_path.exists():
        with timing_path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    # The producer can be killed partway through its last append.
                    if line.endswith("\n"):
                        raise
    if not samples and step_kind in REPORT_ONLY:
        progress = events or [{"name": "analysis", "state": "Success", "elapsed_ns": duration_ns}]
        elapsed_ns = 0
        for sequence, event in enumerate(progress):
            elapsed_ns = max(elapsed_ns, event["elapsed_ns"])
            final = sequence == len(progress) - 1
            samples.append(
                LoadedSample(
                    "",
                    {
                        "sequence": sequence,
                        "elapsed_ns": elapsed_ns,
                        "phase": "analysis_complete" if final else "analysis_progress",
                        "subflow": event["name"],
                        "state_domain": "analysis_complete" if final else "analysis_state",
                    },
                )
            )
    native_input = next((s for s in samples if s.meta["state_domain"] == "native_input"), None)
    terminal_domains = {"native_committed", "analysis_complete"}
    if (
        native_input
        and step_kind in UNCHANGED_LAYOUT
        and samples[-1].meta["state_domain"] not in terminal_domains
    ):
        final = {
            **native_input.meta,
            "sequence": native_input.meta["sequence"] + 1,
            "elapsed_ns": max(samples[-1].meta["elapsed_ns"], duration_ns),
            "phase": "analysis_complete",
            "subflow": "analysis",
            "state_domain": "analysis_complete"
            if (results or {}).get("diagnostic_only")
            else "native_committed",
        }
        samples.append(replace(native_input, meta=final))
    if not samples or samples[-1].meta["state_domain"] not in terminal_domains:
        raise ValueError("tool did not provide a committed final Replay sample")
    uses_shared_geometry = step_kind in UNCHANGED_LAYOUT and all(
        s.meta.get("scope") in {"shared_geometry", "patch"} and not s.has_objects for s in samples
    )
    if uses_shared_geometry and not (results or {}).get("shared_geometry"):
        raise ValueError("shared_geometry Replay requires a frozen geometry snapshot")
    objects, touched, frames, subflows = {}, set(), [], []
    baseline, deleted = {}, {}
    changes_by_kind = {}
    input_base = None
    identities = Identities()
    checkpoint_bytes, chain_bytes, chain_frames = 0, 0, 0
    prev_touched, prev_deleted, prev_restored = set(), {}, set()
    for sequence, loaded in enumerate(samples):
        ref = loaded.geometry_reference(sequence, len(samples) - 1)
        incoming, remove_keys = loaded.consume()
        sample = loaded.meta
        subflow = sample["subflow"]
        if subflow not in subflows:
            subflows.append(subflow)
        relative = f"subflows/{subflows.index(subflow):03d}/frames/{sequence:06d}.json"
        metrics = sample.get("metrics")
        iteration = sample.get("iteration")
        if iteration is None and isinstance(metrics, dict):
            iteration = metrics.get("iteration")
        frame = {
            "sequence": sequence,
            "source_sequence": sample["sequence"],
            "producer": sample.get("producer", tool),
            "scope": sample.get("scope", "full"),
            "elapsed_ns": sample["elapsed_ns"],
            "phase": sample["phase"],
            "subflow": subflow,
            "state_domain": sample["state_domain"],
            "path": relative,
            "iteration": sanitize_floats(iteration),
            "logical": sanitize_floats(sample.get("logical")),
            "metrics": sanitize_floats(metrics if isinstance(metrics, dict) else {}),
        }
        previous = frames[-1] if frames else None
        if ref is not None:
            frame["clip_kind"], frame["clip_seconds"] = classify_clip(
                previous, sample, objects, {}, []
            )
            frames.append(
                _reference_frame(
                    directory, frame, ref, results or {}, touched, deleted, prev_restored
                )
            )
            input_base = InputBase() if ref == "input" else None
            continue

        scope = sample.get("scope")
        independent = input_base is not None and scope in {None, "full"}
        if independent:
            input_base = None
        transition = apply_transition(
            objects,
            incoming,
            scope=scope,
            remove_keys=remove_keys,
            identities=identities,
            input_base=input_base,
        )
        del incoming, remove_keys
        upsert, removed = transition.upsert, transition.removed
        replace_routing = transition.replace_routing
        if sequence:
            changed_kinds = {v["kind"] for v in upsert.values()} | {
                objects[k]["kind"] for k in removed if k in objects
            }
            for kind in changed_kinds:
                changes_by_kind[kind] = changes_by_kind.get(kind, 0) + 1
            # Metadata differences between tool domains do not imply movement.
            touched.update(
                k
                for k, v in upsert.items()
                if v["kind"] in {"instance", "macro"}
                and (
                    k not in objects
                    or v["bbox"] != objects[k]["bbox"]
                    or v.get("pins") != objects[k].get("pins")
                    or (
                        "master" in v
                        and "master" in objects[k]
                        and v["master"] != objects[k]["master"]
                    )
                    or (
                        "orient" in v
                        and "orient" in objects[k]
                        and v["orient"] != objects[k]["orient"]
                    )
                )
            )
            touched.update(
                k for k in removed if k in objects and objects[k]["kind"] in {"instance", "macro"}
            )
        deleted.update({key: objects[key] for key in removed if key in touched and key in objects})
        clip_kind, clip_seconds = classify_clip(previous, sample, objects, upsert, removed)
        checkpoint = independent or sequence in {0, len(samples) - 1} or chain_frames >= 32
        compact_upsert, translated = {}, {}
        if not checkpoint:
            compact_upsert, translated = translations(objects, upsert)
            if len(compact_upsert) + len(translated) + len(removed) >= 10_000:
                delta_bytes = 32 * len(compact_upsert) + 24 * len(translated) + 12 * len(removed)
            else:
                delta_bytes = len(
                    json.dumps([compact_upsert, translated, removed], separators=(",", ":"))
                )
            budget = min(128 * 1024 * 1024, max(256 * 1024, checkpoint_bytes))
            chain_bytes += delta_bytes
            chain_frames += 1
            checkpoint = chain_bytes > budget
        current = transition.commit()
        del transition
        if sequence == 0:
            baseline = current.copy()
        if deleted:
            for key in list(deleted):
                if key in current:
                    del deleted[key]
        restored = {key for key in touched if key in current and current[key] == baseline.get(key)}
        if checkpoint:
            chain_bytes, chain_frames = 0, 0
            state = {"touched": sorted(touched), "deleted": deleted, "restored": sorted(restored)}
        else:
            additions = {
                "touched_add": sorted(touched - prev_touched),
                "deleted_add": {k: v for k, v in deleted.items() if prev_deleted.get(k) != v},
                "deleted_remove": sorted(prev_deleted.keys() - deleted.keys()),
                "restored_add": sorted(restored - prev_restored),
                "restored_remove": sorted(prev_restored - restored),
            }
            state = {"incremental_state": True, **{k: v for k, v in additions.items() if v}}
        prev_touched, prev_deleted, prev_restored = touched.copy(), deleted.copy(), restored
        checkpoint_objects = current
        checkpoint_removed = []
        base_checkpoint = None
        if checkpoint and input_base is not None:
            base_checkpoint = 0
            checkpoint_removed = sorted(input_base.removed)
            replace_routing = input_base.routing_replaced
        elif checkpoint and sequence and baseline:
            changed_from_input = {
                k: v for k, v in current.items() if (b := baseline.get(k)) is not v and b != v
            }
            removed_from_input = [k for k in baseline if k not in current]
            changed_count = len(changed_from_input)
            if len(current) < 10_000:
                reuse = changed_count < len(current) // 2
            else:
                unchanged = len(current) - changed_count
                diff_count = changed_count + len(removed_from_input)
                reuse = unchanged >= 10_000 and diff_count < int(len(current) * 0.90)
            if reuse:
                checkpoint_objects = changed_from_input
                checkpoint_removed = removed_from_input
                base_checkpoint = 0
        relative, encoding, frame_size = write_frame_with_size(
            directory,
            relative,
            {
                "sequence": sequence,
                "base_revision": sequence - 1,
                "checkpoint": checkpoint,
                "base_checkpoint": base_checkpoint,
                "upsert": checkpoint_objects if checkpoint else compact_upsert,
                "translate": {} if checkpoint else translated,
                "remove": checkpoint_removed if checkpoint else removed,
                **({"replace_scope": "routing"} if replace_routing else {}),
                **state,
            },
        )
        if checkpoint:
            checkpoint_bytes = frame_size
        frames.append(
            {
                **frame,
                "clip_kind": clip_kind,
                "clip_seconds": clip_seconds,
                "path": relative,
                "encoding": encoding,
                "object_count": None if input_base is not None else len(current),
                "checkpoint": checkpoint,
            }
        )
        objects = current
    timings = []
    previous_end = 0
    stage_starts = {}
    for event in events:
        if event["state"] == "Ongoing":
            stage_starts.setdefault(event["name"], event["elapsed_ns"])
            continue
        start = stage_starts.pop(event["name"], previous_end)
        end = event["elapsed_ns"]
        # run_fp returns once for four native stages; the Python ledger
        # acknowledges them together. Use each native stage's last sample.
        if step_kind == StepEnum.POST_FLOORPLAN and event["name"] in {
            "create tracks",
            "place io pins",
            "tap cell",
            "PDN",
        }:
            stage_frames = [f["elapsed_ns"] for f in frames if f["subflow"] == event["name"]]
            start = max(previous_end, min(stage_frames, default=previous_end))
            end = max(stage_frames, default=previous_end)
        start = max(0, start)
        end = max(start, end)
        timings.append(
            {
                "name": event["name"],
                "state": event["state"],
                "start_ns": start,
                "end_ns": end,
            }
        )
        previous_end = end
    manifest = {
        "schema": "ecos.replay.v2",
        "attempt_id": attempt,
        "step": step,
        "tool": tool,
        "source": "captured",
        "history_completeness": "sampled",
        "capabilities": {
            "geometry": "report_only"
            if step_kind in REPORT_ONLY
            else (
                "sampled_process"
                if any(count > 1 for count in changes_by_kind.values())
                else "final_diff"
            ),
            "changed_samples_by_kind": changes_by_kind,
            "observed_instance_lifetimes": True,
            "subsample_identity": "unobserved delete/recreate cannot be distinguished",
            "time_quality": "monotonic_anchored",
            "max_sample_gap_ns": max(
                (
                    b["elapsed_ns"] - a["elapsed_ns"]
                    for a, b in zip(frames, frames[1:], strict=False)
                ),
                default=0,
            ),
        },
        "status": "sealed" if defer_completion else "complete",
        "duration_ns": max(
            duration_ns,
            *(frame["elapsed_ns"] for frame in frames),
            *(timing["end_ns"] for timing in timings),
        ),
        "frames": frames,
        "subflows": subflows,
        "subflow_timing": timings,
        "geometry_detail": "shared_geometry"
        if uses_shared_geometry
        else "report_only"
        if step_kind in REPORT_ONLY
        else "physical_bounds",
        "started_at_unix_ns": started_unix_ns,
        **(results or {}),
        "unavailable": list(dict.fromkeys(unavailable)),
    }
    if defer_completion:
        from chipcompiler.replay.integrity import inventory

        manifest["files"] = inventory(directory)
    atomic_json(directory / "manifest.json", manifest)
    # Raw samples are staging data; published checkpoints/diffs own the history.
    shutil.rmtree(capture_dir)
    update_pointer(
        root,
        {
            "schema": manifest["schema"],
            "status": manifest["status"],
            "attempt_id": attempt,
            "manifest": f"attempts/{attempt}/manifest.json",
        },
        expected=attempt,
        allow_missing=not defer_completion,
    )
