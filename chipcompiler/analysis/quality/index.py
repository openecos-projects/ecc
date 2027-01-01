"""Optional bounded project summary. No cache is allowed to override live evidence."""

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
from pathlib import Path

from chipcompiler.utility.file import default_dir_mode, default_file_mode, ensure_user_rw_mode

from .assessment import Assessment
from .files import MIB, open_directory
from .project import Project, QualityError
from .reader import identifier, mapping, records
from .resources import observe

ANALYSIS_VERSION = "ecc.quality/1"
_NAME = "ecc-quality-index.v1.json"
_INDEX = Path("analysis", _NAME)
_KIND = "ecc.project.quality"
_LIMIT = 4 * MIB


def _encode(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(data: object) -> str:
    return hashlib.sha256(_encode(data)).hexdigest()


def _row(report: Assessment) -> dict:
    sample = report.sample
    facts = []
    for step in report.ws.steps:
        obs = observe(report, step)
        if obs.success or obs.failed:
            facts.append(
                {
                    "step": obs.step,
                    "tool": obs.tool,
                    "state": "success" if obs.success else "failed",
                    "seconds": obs.seconds,
                    "peakRssMiB": obs.rss,
                    "conditions": list(obs.conditions),
                }
            )
    return {
        "workspaceId": sample["workspaceId"],
        "workspaceRevision": sample["workspaceRevision"],
        "context": _digest(sample["fingerprint"]),
        "parameters": _digest((sample["parameters"], report.settings.by_step)),
        "resourceContext": _digest(
            [step.get("resource_observation", {}) for step in report.ws.steps]
        ),
        "parametersComplete": sample["parametersComplete"],
        "metrics": sample["metrics"],
        "states": {k: v for k, v in sample["states"].items() if k != "eligibility"},
        "scope": report.plan,
        "steps": facts,
    }


def _document(project: Project, reports: list[Assessment]) -> dict:
    return {
        "kind": _KIND,
        "schemaVersion": 1,
        "analysisVersion": ANALYSIS_VERSION,
        "project": _digest(project.document.get("project_id") or project.document.get("name")),
        "records": [_row(report) for report in reports],
    }


def _owned(data: dict) -> bool:
    return (
        data.get("kind") == _KIND
        and data.get("schemaVersion") == 1
        and isinstance(data.get("records"), list)
    )


def _writable(project: Project) -> None:
    # Do not create anything inside a workspace named "analysis".
    if (
        any(
            item.get("workspace_id") == _INDEX.parent.name
            for item in records(project.document.get("workspaces"))
        )
        or (project.path / _INDEX.parent / "home").exists()
    ):
        raise QualityError("The project analysis directory conflicts with a workspace.")


def _publish(project: Project, payload: bytes | None) -> None:
    if payload and len(payload) > _LIMIT:
        raise QualityError("Reduce the history window before refreshing the index.")
    _writable(project)
    try:
        if payload is None and project._stat(_INDEX) is None:
            return
        if payload is not None:
            with (
                open_directory(project.path, Path(".")) as root,
                contextlib.suppress(FileExistsError),
            ):
                os.mkdir(_INDEX.parent.name, default_dir_mode(), dir_fd=root)
        with open_directory(project.path, _INDEX.parent) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                st = os.stat(_NAME, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                st = None
            if st and (
                not stat.S_ISREG(st.st_mode)
                or not _owned(mapping(project.read_json(_INDEX, limit=_LIMIT)))
            ):
                raise QualityError("Refusing to replace an unrecognized project file.")
            if payload is None:
                if st is not None:
                    os.unlink(_NAME, dir_fd=fd)
                return
            part = f".quality-{secrets.token_hex(12)}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            out = os.open(part, flags, 0o600, dir_fd=fd)
            try:
                target_mode = (
                    ensure_user_rw_mode(st.st_mode) if st is not None else default_file_mode()
                )
                with os.fdopen(out, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fchmod(stream.fileno(), target_mode)
                    os.fsync(stream.fileno())
                os.replace(part, _NAME, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(part, dir_fd=fd)
    except OSError as exc:
        raise QualityError(
            "Cannot publish the project analysis index.", "QUALITY_UNAVAILABLE"
        ) from exc


def index_status(
    project: Project, reports: list[Assessment], *, refresh: bool, clear: bool = False
) -> dict:
    """Verify the saved window against current facts, ignoring any stored advice."""
    status = {"status": "absent", "bytes": 0, "stored": 0, "matched": 0}
    if clear:
        _publish(project, None)
        return status
    if refresh:
        payload = _encode(_document(project, reports))
        _publish(project, payload)
        return {
            "status": "current",
            "bytes": len(payload),
            "stored": len(reports),
            "matched": len(reports),
        }
    stamp = project._stat(_INDEX)
    if stamp is None:
        return status
    status.update(status="invalid", bytes=stamp[2])
    saved = mapping(project.read_json(_INDEX, limit=_LIMIT))
    if not _owned(saved):
        return status
    expected = _document(project, reports)
    rows = {
        row["workspaceId"]: row
        for row in records(saved["records"])
        if identifier(row.get("workspaceId"))
    }
    if len(rows) != len(saved["records"]) or len(rows) > 65:
        return status
    status.update(stored=len(rows))
    if any(saved.get(key) != expected[key] for key in ("analysisVersion", "project")):
        return {**status, "status": "stale"}
    matched, stale = 0, False
    for live in expected["records"]:
        previous = rows.get(live["workspaceId"])
        if previous == live:
            matched += 1
        elif previous is not None:
            stale = True
    if any(key not in project.workspaces for key in rows):
        stale = True
    state = "stale" if stale else "current" if matched == len(reports) else "partial"
    return {**status, "status": state, "matched": matched}
