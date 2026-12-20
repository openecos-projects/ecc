"""Each step's run results, kept in its own step directory.

Whenever the flow saves its ledger it records how each step's runs went (state, runtime,
peak memory, checklist status and waiver, skip reason, resource observation, the failure
record, the tool's notices and the markers of a run in progress) in ``<step
dir>/state.json``, then generates ``home/flow.json`` from the same records with a digest
of those results. On load, a ledger that still matches its digest takes each step's
results from the step directories, so an interrupted save resolves to what the step
directories hold. A ledger whose results were edited by another writer (ECOS, recovery
tools) no longer matches its digest and keeps its own results.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final, cast

from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.data.step.generation_verify import (
    generation_store_lock,
    read_generation_head,
    verify_generation_head_and_manifest,
)
from chipcompiler.data.types import StateEnum
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.utility.file import PostReplaceFsyncError, write_text_atomic

STATE_FILE: Final = "state.json"
SCHEMA_VERSION: Final = 1
POINTER_FIELDS: Final = ("active_generation_id", "manifest_sha256")
HeadSnapshot = tuple[str, str, int]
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


def existing_step_generation_roots(
    workspace_directory: Path,
    records: Sequence[Mapping[str, object]],
) -> list[Path]:
    """Return sorted step ``.generations`` lock targets for ALL ledger steps (R14-F07/F08).

    Includes steps whose directory does not exist yet so workspace ``home/.step_locks/<step>.lock``
    serializes dynamic step creation and first-generation publication with zero AB/BA deadlocks.
    """
    roots: set[Path] = set()
    for record in records:
        directory = _directory(record)
        if directory is None:
            continue
        roots.add(workspace_directory / directory / ".generations")
    return sorted(roots)


def synchronize_step_generation_pointers(
    workspace_directory: Path,
    records: Sequence[Mapping[str, object]],
) -> dict[str, HeadSnapshot | None]:
    """Validate and derive one authoritative generation pointer pair BEFORE ledger/state save.

    Ensures ``home/flow.json``, ``step_results_digest``, and every ``<step>/state.json`` see the
    exact same ``(active_generation_id, manifest_sha256)`` pair, rejects incomplete or fabricated
    pointers even when a step directory is absent, and returns the observed on-disk Head snapshot
    including ``writer_generation`` so ``persist_step_results`` and final ledger commit detect
    ANY concurrent Head change (R10-05 / R11-05 / R12-05).
    """
    observed_heads: dict[str, HeadSnapshot | None] = {}
    for record in records:
        step_name = str(record.get("name") or "step")
        rec_gen, rec_sha = validate_generation_pointer(record, step_name=step_name)
        directory = _directory(record)
        step_dir = (workspace_directory / directory) if directory is not None else None
        if step_dir is None or not step_dir.is_dir():
            if rec_gen is not None:
                raise WorkspaceError(
                    "workspace.revision_conflict",
                    (
                        f"Step '{step_name}' claims generation pointer ({rec_gen!r}) "
                        "without an existing step directory or committed Head."
                    ),
                    category="concurrency",
                )
            continue
        assert directory is not None
        with generation_store_lock(step_dir / ".generations", create=False):
            head = read_generation_head(step_dir, expected_step_id=step_name)
            observed_heads[directory] = (
                None
                if head is None
                else (head.active_generation_id, head.manifest_sha256, head.writer_generation)
            )
            if head is None:
                if rec_gen is not None:
                    raise WorkspaceError(
                        "workspace.revision_conflict",
                        (
                            f"Step '{step_name}' claims generation pointer ({rec_gen!r}) "
                            "without an authoritative committed Head."
                        ),
                        category="concurrency",
                    )
                continue
            if rec_gen is not None:
                if rec_gen != head.active_generation_id or rec_sha != head.manifest_sha256:
                    raise WorkspaceError(
                        "workspace.revision_conflict",
                        (
                            f"Step '{step_name}' ledger pointer "
                            f"({rec_gen!r}, {rec_sha!r}) does not match authoritative Head "
                            f"({head.active_generation_id!r}, {head.manifest_sha256!r})."
                        ),
                        category="concurrency",
                    )
                verify_generation_head_and_manifest(step_dir, head, expected_step_id=step_name)
            elif record.get("state") == StateEnum.Success.value:
                verify_generation_head_and_manifest(step_dir, head, expected_step_id=step_name)
                if isinstance(record, MutableMapping):
                    mutable = cast("MutableMapping[str, object]", record)
                    mutable["active_generation_id"] = head.active_generation_id
                    mutable["manifest_sha256"] = head.manifest_sha256
    return observed_heads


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


def verify_observed_heads(
    workspace_directory: Path,
    records: Sequence[Mapping[str, object]],
    expected_heads: Mapping[str, HeadSnapshot | None],
) -> None:
    """Re-verify every step's on-disk Head (including ``writer_generation``) right before final
    ``home/flow.json`` persistence so earlier steps cannot advance before ledger commit (R12-05).
    """
    for record in records:
        step_name = str(record.get("name") or "step")
        directory = _directory(record)
        if directory is None:
            continue
        step_dir = workspace_directory / directory
        if not step_dir.is_dir():
            if expected_heads.get(directory) is not None:
                raise WorkspaceError(
                    "workspace.revision_conflict",
                    f"Step directory '{directory}' vanished before final ledger commit.",
                    category="concurrency",
                )
            continue
        with generation_store_lock(step_dir / ".generations", create=False):
            head = read_generation_head(step_dir, expected_step_id=step_name)
            observed: HeadSnapshot | None = (
                None
                if head is None
                else (head.active_generation_id, head.manifest_sha256, head.writer_generation)
            )
            if expected_heads.get(directory) != observed:
                raise WorkspaceError(
                    "workspace.revision_conflict",
                    (
                        f"Concurrent generation Head change on '{step_name}' before "
                        f"ledger commit: expected {expected_heads.get(directory)!r}, "
                        f"observed {observed!r}."
                    ),
                    category="concurrency",
                )


def persist_step_results(
    workspace_directory: Path,
    records: Sequence[Mapping[str, object]],
    *,
    expected_heads: Mapping[str, HeadSnapshot | None] | None = None,
) -> list[tuple[Path, str | None]]:
    """Write ``state.json`` into every existing step directory whose results changed.

    Returns each written file with its previous content (None when it did not
    exist) so the caller can roll back. Any failure (``OSError``, ``WorkspaceError``,
    etc.) rolls back every file already written before re-raising (F04 / F05 / R11-05).
    When *expected_heads* is provided (from :func:`synchronize_step_generation_pointers`),
    persists the exact already-synchronized record and fails closed if any step's on-disk
    Head changed concurrently between synchronization and persistence.
    """
    written: list[tuple[Path, str | None]] = []
    try:
        for record in records:
            step_name = str(record.get("name") or "step")
            rec_gen, rec_sha = validate_generation_pointer(record, step_name=step_name)
            directory = _directory(record)
            if directory is None or not (workspace_directory / directory).is_dir():
                if rec_gen is not None:
                    raise WorkspaceError(
                        "workspace.revision_conflict",
                        (
                            f"Step '{step_name}' claims generation pointer ({rec_gen!r}) "
                            "without an existing step directory or committed Head."
                        ),
                        category="concurrency",
                    )
                continue
            step_dir = workspace_directory / directory
            path = step_dir / STATE_FILE
            with generation_store_lock(step_dir / ".generations", create=False):
                head = read_generation_head(step_dir, expected_step_id=step_name)
                observed: HeadSnapshot | None = (
                    None
                    if head is None
                    else (head.active_generation_id, head.manifest_sha256, head.writer_generation)
                )
                if expected_heads is not None:
                    if expected_heads.get(directory) != observed:
                        raise WorkspaceError(
                            "workspace.revision_conflict",
                            (
                                f"Concurrent generation Head change on '{step_name}' during "
                                f"ledger save: expected {expected_heads.get(directory)!r}, "
                                f"observed {observed!r}."
                            ),
                            category="concurrency",
                        )
                    # R13-09: Validate the record's pointer pair against the verified Head
                    # snapshot even when disk Head matches expected_heads.
                    if head is None:
                        if rec_gen is not None:
                            raise WorkspaceError(
                                "workspace.revision_conflict",
                                (
                                    f"Step '{step_name}' claims generation pointer ({rec_gen!r}) "
                                    "without an authoritative committed Head."
                                ),
                                category="concurrency",
                            )
                    else:
                        if rec_gen is not None and (
                            rec_gen != head.active_generation_id or rec_sha != head.manifest_sha256
                        ):
                            raise WorkspaceError(
                                "workspace.revision_conflict",
                                (
                                    f"Step '{step_name}' ledger pointer "
                                    f"({rec_gen!r}, {rec_sha!r}) does not match authoritative "
                                    f"Head ({head.active_generation_id!r}, "
                                    f"{head.manifest_sha256!r})."
                                ),
                                category="concurrency",
                            )
                        if rec_gen is None and record.get("state") == StateEnum.Success.value:
                            raise WorkspaceError(
                                "workspace.revision_conflict",
                                (
                                    f"Step '{step_name}' is marked Success without a matching "
                                    f"generation pointer for authoritative Head "
                                    f"({head.active_generation_id!r})."
                                ),
                                category="concurrency",
                            )
                        if rec_gen is not None or record.get("state") == StateEnum.Success.value:
                            verify_generation_head_and_manifest(
                                step_dir, head, expected_step_id=step_name
                            )
                    effective_record: Mapping[str, object] = record
                elif head is not None:
                    if rec_gen is not None and (
                        rec_gen != head.active_generation_id or rec_sha != head.manifest_sha256
                    ):
                        raise WorkspaceError(
                            "workspace.revision_conflict",
                            (
                                f"Step '{step_name}' ledger pointer "
                                f"({rec_gen!r}, {rec_sha!r}) does not match authoritative Head "
                                f"({head.active_generation_id!r}, {head.manifest_sha256!r})."
                            ),
                            category="concurrency",
                        )
                    if rec_gen is not None:
                        verify_generation_head_and_manifest(
                            step_dir, head, expected_step_id=step_name
                        )
                        effective_record = record
                    elif record.get("state") == StateEnum.Success.value:
                        verify_generation_head_and_manifest(
                            step_dir, head, expected_step_id=step_name
                        )
                        effective_record = {
                            **record,
                            "active_generation_id": head.active_generation_id,
                            "manifest_sha256": head.manifest_sha256,
                        }
                    else:
                        effective_record = record
                else:
                    if rec_gen is not None:
                        raise WorkspaceError(
                            "workspace.revision_conflict",
                            (
                                f"Step '{step_name}' claims generation pointer ({rec_gen!r}) "
                                "without an authoritative committed Head."
                            ),
                            category="concurrency",
                        )
                    effective_record = record
                text = _state_text(effective_record)
                previous = _read_text(path)
                if previous == text:
                    continue
                # R15-06 / R16-04: Record rollback entry ONLY when os.replace actually occurred
                # (either write succeeded or PostReplaceFsyncError fired after replace) so a
                # pre-replace EIO never rewrites or unlinks an untouched committed state.json.
                try:
                    write_text_atomic(path, text)
                except PostReplaceFsyncError:
                    written.append((path, previous))
                    raise
                written.append((path, previous))
    except Exception as exc:
        restore_errors = restore_step_results(written)
        if restore_errors:
            failed_paths = ", ".join(str(p) for p, _ in restore_errors)
            raise WorkspaceError(
                "workspace.revision_conflict",
                (
                    "Failed to restore per-step state files after step result write failure "
                    f"({failed_paths}); commit durability is uncertain."
                ),
                category="concurrency",
                details={"commit_uncertain": True, "stage": "step_state_rollback"},
            ) from exc
        if isinstance(exc, PostReplaceFsyncError):
            raise WorkspaceError(
                "workspace.revision_conflict",
                (
                    f"Step directory fsync failed after replacing state.json ({exc}); "
                    "rolled back per-step projections, commit durability was uncertain."
                ),
                category="concurrency",
                details={
                    "commit_uncertain": True,
                    "stage": "step_state_fsync",
                    "rolled_back": True,
                },
            ) from exc
        raise
    return written


def restore_step_results(written: Sequence[tuple[Path, str | None]]) -> list[tuple[Path, OSError]]:
    """Put back the files :func:`persist_step_results` replaced; return any unrecoverable errors.

    If writing back a previous ``state.json`` fails before replace (e.g. ``ENOSPC``), immediately
    unlink the uncommitted ``state.json`` so a stale per-step projection can NEVER resurrect
    uncommitted state over the committed ``home/flow.json`` on reload (R13-06). If only the
    post-replace directory ``fsync`` fails (``PostReplaceFsyncError``), preserve the restored
    previous content on disk while surfacing the durability error (R15-06).
    """
    errors: list[tuple[Path, OSError]] = []
    for path, previous in reversed(written):
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            elif _read_text(path) != previous:
                write_text_atomic(path, previous)
        except PostReplaceFsyncError as exc:
            errors.append((path, exc))
        except OSError as exc:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            errors.append((path, exc))
    return errors


def apply_step_results(
    document: MutableMapping[str, object], workspace_directory: Path, *, digest_field: str
) -> None:
    """Take each step's results from its step directory, for a ledger generated here.

    A document whose results no longer match the digest it was generated with
    was written by someone else and is left unchanged.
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
        if (
            stored is None
            or stored.get("step") != record.get("name")
            or stored.get("tool") != record.get("tool")
        ):
            continue
        # R14-F05: Never allow an uncommitted per-step projection to resurrect Success over a
        # committed non-Ongoing, non-Success ledger state (e.g. Unstart after an interrupted
        # save or failed ENOSPC/EROFS rollback).
        if stored.get("state") == StateEnum.Success.value and record.get("state") not in {
            StateEnum.Ongoing.value,
            StateEnum.Success.value,
        }:
            continue
        replace_step_results(cast("dict[str, object]", record), stored)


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


def _state_text(record: Mapping[str, object]) -> str:
    document = {
        "schema_version": SCHEMA_VERSION,
        "step": record.get("name"),
        "tool": record.get("tool"),
        **step_results(record),
    }
    return json.dumps(document, indent=2, default=str) + "\n"


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _load(path: Path) -> Mapping[str, object] | None:
    try:
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    stored = cast("dict[str, object]", parsed)
    if stored.get("schema_version") != SCHEMA_VERSION:
        return None
    # R10-05: Reject state.json carrying an incomplete or malformed generation pointer pair.
    try:
        validate_generation_pointer(stored, step_name=str(stored.get("step") or path.parent.name))
    except WorkspaceError:
        return None
    return stored
