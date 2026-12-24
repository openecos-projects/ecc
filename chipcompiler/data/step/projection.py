"""Read-only state.json projection and the result digest shared with the ledger writer."""

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Final, cast

from chipcompiler.data.step.names import recorded_step_directory
from chipcompiler.data.types import StateEnum
from chipcompiler.diagnostics.core.model import WorkspaceError

STATE_FILE: Final = "state.json"
SCHEMA_VERSION: Final = 1
POINTER_FIELDS: Final = ("active_generation_id", "manifest_sha256")
#: Ledger record fields that describe a step's runs rather than the flow plan.
RESULT_FIELDS: Final = (
    "state",
    "runtime",
    "peak memory (mb)",
    "checklist",
    "checklist_status",
    "resource_observation",
    "checklist_waiver",
    "skip_reason",
    "skipped_at",
    "failure",
    "notices",
    "active_generation_id",
    "manifest_sha256",
)
#: ``info`` entries that mark a run in progress.
RUN_MARKERS: Final = ("execution", "runtime_operation")


_HEX_DIGITS: Final = frozenset("0123456789abcdef")


def is_valid_sha256_hex(value: object) -> bool:
    """Return True iff *value* is a canonical 64-char lowercase hexadecimal SHA-256 digest."""
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_DIGITS for ch in value)


def validate_generation_pointer(
    record: Mapping[str, object],
    *,
    step_name: str = "step",
) -> tuple[str | None, str | None]:
    """Validate ``(active_generation_id, manifest_sha256)`` as an indivisible pair (R17-05)."""
    has_gen_key = "active_generation_id" in record
    has_sha_key = "manifest_sha256" in record
    if not has_gen_key and not has_sha_key:
        return None, None
    rec_gen = record.get("active_generation_id")
    rec_sha = record.get("manifest_sha256")
    valid_gen = isinstance(rec_gen, str) and bool(rec_gen.strip())
    valid_sha = is_valid_sha256_hex(rec_sha)
    if has_gen_key != has_sha_key or not valid_gen or not valid_sha:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            (
                f"Incomplete or malformed generation pointer on step '{step_name}': "
                "active_generation_id and a 64-hex manifest_sha256 must be persisted together."
            ),
            category="concurrency",
        )
    return cast("str", rec_gen), cast("str", rec_sha)


def step_results(record: Mapping[str, object]) -> dict[str, object]:
    """The results one ledger record holds about its step's runs."""
    results = {field: record[field] for field in RESULT_FIELDS if field in record}
    info = record.get("info")
    if isinstance(info, Mapping):
        markers = cast("Mapping[str, object]", info)
        present = {marker: markers[marker] for marker in RUN_MARKERS if marker in markers}
        if present:
            results["run_markers"] = present
    return results


def results_digest(records: Iterable[object]) -> str:
    """A digest of every record's step results, in ledger order."""
    payload = [
        [entry.get("name"), entry.get("tool"), _directory(entry), step_results(entry)]
        for entry in _records(records)
    ]
    text = json.dumps(payload, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def apply_step_results(
    document: Mapping[str, object], workspace_directory: Path, *, digest_field: str
) -> None:
    """Take each step's results from its step directory, for a ledger generated here.

    A document whose results no longer match the digest it was generated with
    was written by someone else and is left unchanged.
    """
    for record, stored in read_step_projections(
        document, workspace_directory, digest_field=digest_field
    ):
        replace_step_results(record, stored)


def read_step_projections(
    document: Mapping[str, object], workspace_directory: Path, *, digest_field: str
) -> Iterator[tuple[dict[str, object], Mapping[str, object]]]:
    """Yield matching ledger records and stored state without modifying the document.

    A document whose results no longer match its digest was edited externally.
    In that case the ledger itself is authoritative.
    """
    steps = document.get("steps")
    if not isinstance(steps, list) or document.get(digest_field) != results_digest(
        cast("list[object]", steps)
    ):
        return
    for record in _records(cast("list[object]", steps)):
        directory = _directory(record)
        if directory is None:
            continue
        stored = _load(workspace_directory / directory / STATE_FILE)
        if stored is None or not matches_step_projection(record, stored):
            continue
        yield cast("dict[str, object]", record), stored


def matches_step_projection(
    record: Mapping[str, object],
    stored: Mapping[str, object],
    *,
    recover_unknown_state: bool = False,
) -> bool:
    """Check identity and generation before accepting a per-step result."""
    if (
        stored.get("schema_version") != SCHEMA_VERSION
        or stored.get("step") != record.get("name")
        or stored.get("tool") != record.get("tool")
    ):
        return False
    try:
        validate_generation_pointer(stored, step_name=str(record.get("name")))
    except WorkspaceError:
        return False
    # A stale state.json must never restore Success after a reset or failed save.
    # Project queries may recover an unknown state before validating the merged ledger.
    if stored.get("state") != StateEnum.Success.value:
        return True
    state = record.get("state")
    return state in (StateEnum.Ongoing, StateEnum.Success) or (
        recover_unknown_state and state not in tuple(StateEnum)
    )


def replace_step_results(record: dict[str, object], stored: Mapping[str, object]) -> None:
    """Replace only run data, preserving the flow plan and declared inputs."""
    for field in RESULT_FIELDS:
        if field in POINTER_FIELDS:
            continue
        if field in stored:
            record[field] = stored[field]
        else:
            record.pop(field, None)
    # R10-05: Replace or clear (active_generation_id, manifest_sha256) strictly as one pair.
    stored_gen = stored.get("active_generation_id")
    stored_sha = stored.get("manifest_sha256")
    if (
        isinstance(stored_gen, str)
        and bool(stored_gen.strip())
        and isinstance(stored_sha, str)
        and bool(stored_sha.strip())
    ):
        record["active_generation_id"] = stored_gen
        record["manifest_sha256"] = stored_sha
    else:
        record.pop("active_generation_id", None)
        record.pop("manifest_sha256", None)
    markers = stored.get("run_markers")
    present: Mapping[str, object] = (
        cast("Mapping[str, object]", markers) if isinstance(markers, Mapping) else {}
    )
    info = record.get("info")
    if not isinstance(info, dict):
        if not present:
            return
        info = {}
        record["info"] = info
    entries = cast("dict[str, object]", info)
    for marker in RUN_MARKERS:
        if marker in present:
            entries[marker] = present[marker]
        else:
            entries.pop(marker, None)


def _records(records: Iterable[object]) -> list[Mapping[str, object]]:
    return [cast("Mapping[str, object]", record) for record in records if isinstance(record, dict)]


def _directory(record: Mapping[str, object]) -> str | None:
    try:
        return recorded_step_directory(record)
    except ValueError:
        return None


def _load(path: Path) -> Mapping[str, object] | None:
    try:
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return cast("dict[str, object]", parsed)
