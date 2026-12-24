"""Validate a Harden GDS against its recorded merge status and content digest."""

from pathlib import Path

from chipcompiler.data.artifacts.identity import file_fingerprint
from chipcompiler.utility import JsonReadError, json_read_strict
from chipcompiler.utility.json import JsonObject, json_read_object

_ABSTRACT_GDS_ADVISORY = (
    "Abstract/routing-only GDS (standard-cell and IO GDS not merged) - not foundry tapeout GDS"
)
_MISSING_METADATA_ADVISORY = (
    "Harden GDS merge status was not recorded - cannot verify whether standard-cell and IO GDS"
    " layouts were merged"
)
_UNREADABLE_METADATA_ADVISORY = (
    "Harden GDS merge metadata is unreadable - cannot verify whether standard-cell and IO GDS"
    " layouts were merged"
)
_MISMATCHED_METADATA_ADVISORY = (
    "Harden GDS merge metadata does not match the current GDS file - cannot verify whether"
    " standard-cell and IO GDS layouts were merged"
)


def gds_merge_metadata_path(gds_path: Path) -> Path:
    return gds_path.with_suffix(".merge.json")


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def missing_master_summary(metadata: Path) -> str | None:
    """Describe incomplete stream-out, including legacy count-only merge records."""
    if not metadata.is_file():
        return None
    data = json_read_object(metadata)
    masters = data.get_list("unmerged_abstract_masters") or data.get_list("missing_macro_gds")
    missing = data.get_number("missing_count") or data.get_number("missing") or len(masters)
    if data.get("status") != "partial" and not masters and missing <= 0:
        return None
    labels = []
    for master in masters:
        if isinstance(master, str):
            labels.append(master)
            continue
        entry = JsonObject(master)
        name = entry.get_str("master") or entry.get_str("name")
        count = entry.get_number("instance_count")
        if count is None:
            count = entry.get_number("instances")
        if name:
            labels.append(f"{name} ({count} instances)" if count is not None else name)
    detail = ", ".join(labels) or f"{missing or 'unknown'} master(s), names unavailable"
    return f"Non-manufacturing GDS with unmerged abstract masters: {detail}"


def harden_gds_merge_advisory(gds_path: Path) -> str | None:
    """Return a non-signoff warning for a Harden GDS, or None only for a verified complete merge."""
    metadata = gds_merge_metadata_path(gds_path)
    try:
        document = json_read_strict(metadata)
    except FileNotFoundError:
        return _MISSING_METADATA_ADVISORY
    except (JsonReadError, OSError):
        return _UNREADABLE_METADATA_ADVISORY
    if not isinstance(document, dict):
        return _UNREADABLE_METADATA_ADVISORY
    schema_version = document.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        return _UNREADABLE_METADATA_ADVISORY
    status = document.get("status")
    merged_count = _nonnegative_int(document.get("merged_count"))
    missing_count = _nonnegative_int(document.get("missing_count"))
    recorded_sha = document.get("gds_sha256")
    advisory = document.get("advisory")
    if (
        merged_count is None
        or missing_count is None
        or not isinstance(recorded_sha, str)
        or len(recorded_sha) != 64
        or not isinstance(advisory, str)
    ):
        return _UNREADABLE_METADATA_ADVISORY
    try:
        current_sha = file_fingerprint(gds_path)
    except OSError:
        return _UNREADABLE_METADATA_ADVISORY
    if recorded_sha != current_sha:
        return _MISMATCHED_METADATA_ADVISORY
    if status == "complete":
        if missing_count != 0 or advisory != "":
            return _UNREADABLE_METADATA_ADVISORY
        return None
    if status == "partial":
        if merged_count == 0 or missing_count == 0:
            return _UNREADABLE_METADATA_ADVISORY
        return advisory if advisory.strip() else _ABSTRACT_GDS_ADVISORY
    if status == "abstract":
        if merged_count != 0:
            return _UNREADABLE_METADATA_ADVISORY
        return advisory if advisory.strip() else _ABSTRACT_GDS_ADVISORY
    return _UNREADABLE_METADATA_ADVISORY
