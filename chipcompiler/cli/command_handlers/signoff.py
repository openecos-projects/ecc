import io
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.discovery import resolve_loaded_workspace, workspace_display
from chipcompiler.engine.signoff.export import SignoffAdditionalFileError, SignoffExportError

_MAX_ADDITIONAL_TOTAL = 64 * 1024 * 1024
_MAX_ADDITIONAL_FILE = 16 * 1024 * 1024
_MAX_ADDITIONAL_ENTRIES = 256


def inspect(command_input, ctx: CommandContext) -> CommandResult:
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    if failure is not None:
        return failure

    from chipcompiler.engine.signoff.export import inspect_signoff_package

    resolve_lineage = getattr(command_input, "resolve_lineage", True)
    review = (
        inspect_signoff_package(workspace)
        if resolve_lineage
        else inspect_signoff_package(workspace, resolve_lineage=False)
    )
    raw_provenance = review.get("provenance")
    provenance = raw_provenance if isinstance(raw_provenance, dict) else {}
    project = ctx.project
    header: dict[str, Any] = {
        "signoff": "inspect",
        "status": review.get("status", "blocked"),
        "workspace": workspace_display(command_input, ctx),
        "export": disclosure_cmd("ecc signoff export -o <path>", project, ctx.run_id),
        "report": disclosure_cmd("ecc report summary", project, ctx.run_id),
    }
    if provenance.get("packageScope"):
        header["package_scope"] = provenance["packageScope"]
    if provenance.get("sourceWorkspaceId"):
        header["source_workspace_id"] = provenance["sourceWorkspaceId"]
    records = [header]
    for group in review.get("groups", []):
        records.append(
            {
                "group": group.get("id", ""),
                "label": group.get("label", ""),
                "status": group.get("status", ""),
                "available": group.get("available"),
                "expected": group.get("expected"),
                "summary": group.get("summary"),
            }
        )
    for risk in review.get("risks", []):
        record = {
            "risk": risk.get("severity", ""),
            "title": risk.get("title", ""),
            "summary": risk.get("summary", ""),
        }
        details = risk.get("details") or []
        if details:
            first = details[0]
            record["location"] = first.get("location", "")
            record["reason"] = first.get("reason", "")
            record["detail_count"] = len(details)
        records.append(record)

    # Inspection is advisory: blocked readiness is data, not a command failure.
    return CommandResult.ok(records)


def export(command_input, ctx: CommandContext) -> CommandResult:
    try:
        additional_files = _read_additional_files(command_input.additional_files)
    except (OSError, tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
        return CommandResult.err([error_record("invalid_additional_files", reason=str(exc))])

    if ctx.manifest_error or not Path(ctx.run_dir).is_dir():
        # Report selection or missing-directory errors before taking the lock:
        # workspace_lock would otherwise create a stray <name>.lock file.
        _workspace, failure = resolve_loaded_workspace(command_input, ctx)
        if failure is not None:
            return failure
    try:
        from chipcompiler.cli.project.revision import expected_revision_error
        from chipcompiler.engine.signoff.export import export_signoff_package_archive
        from chipcompiler.utility.workspace_lock import workspace_lock

        with workspace_lock(Path(ctx.run_dir), blocking=not command_input.no_wait):
            workspace, failure = resolve_loaded_workspace(command_input, ctx)
            if failure is not None:
                return failure
            revision_error = expected_revision_error(
                ctx.run_dir, command_input.expected_revision, workspace_id=ctx.run_id
            )
            if revision_error is not None:
                return revision_error
            resolve_lineage = getattr(command_input, "resolve_lineage", True)
            export_kwargs: dict[str, Any] = {"include_debug": command_input.include_debug}
            if not resolve_lineage:
                export_kwargs["resolve_lineage"] = False
            output_path = export_signoff_package_archive(
                workspace,
                command_input.output_path,
                additional_files,
                **export_kwargs,
            )
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except SignoffAdditionalFileError as exc:
        # The stream itself was well-formed, but one of its files cannot go
        # into the collected package (for example its path is already taken).
        return CommandResult.err([error_record("invalid_additional_files", reason=str(exc))])
    except SignoffExportError as exc:
        return CommandResult.err(
            [
                error_record(
                    "signoff_incomplete",
                    reason=str(exc),
                    inspect=disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
                )
            ]
        )
    except OSError as exc:
        # An unwritable destination, a directory in place of the output
        # path, or a full disk is a failed export, never a traceback.
        return CommandResult.err(
            [
                error_record(
                    "signoff_export_failed",
                    reason=str(exc),
                    inspect=disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
                )
            ]
        )
    return CommandResult.ok(
        [
            {
                "signoff": "export",
                "status": "exported",
                "path": output_path,
                "inspect_cmd": disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
            }
        ]
    )


def _read_additional_files(source: str | None) -> list[dict[str, str]] | None:
    if source is None:
        return None
    if source != "-":
        raise ValueError("--additional-files only accepts '-' for a stdin tar stream")
    stream: Any = getattr(sys.stdin, "buffer", sys.stdin)
    if isinstance(stream, io.TextIOBase):
        raise ValueError("--additional-files requires a binary stdin stream")
    result: list[dict[str, str]] = []
    names: set[str] = set()
    total = 0
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            if len(result) >= _MAX_ADDITIONAL_ENTRIES:
                raise ValueError("additional-files tar has too many entries")
            if not member.isfile():
                raise ValueError(f"additional-files entry is not a regular file: {member.name}")
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or not path.parts
                or any(part in {"", ".", ".."} for part in path.parts)
            ):
                raise ValueError(f"invalid additional-files path: {member.name}")
            name = path.as_posix()
            if name in names:
                raise ValueError(f"duplicate additional-files path: {name}")
            if member.size < 0 or member.size > _MAX_ADDITIONAL_FILE:
                raise ValueError(f"additional-files entry is too large: {name}")
            total += member.size
            if total > _MAX_ADDITIONAL_TOTAL:
                raise ValueError("additional-files tar exceeds the total size limit")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"cannot read additional-files entry: {name}")
            payload = extracted.read(_MAX_ADDITIONAL_FILE + 1)
            if len(payload) != member.size:
                raise ValueError(f"truncated additional-files entry: {name}")
            result.append({"archivePath": name, "content": payload.decode("utf-8")})
            names.add(name)
    return result
