"""Publication policy for RCX extraction artifacts.

iRCX writes extraction results to ``<data_dir>/spef_writer``. This module
resolves the RCX step directories, clears stale extraction artifacts before a
run, and publishes the SPEFs and their optional feature summary together.
A failed pass restores the previous set; a successful pass leaves no backups.
"""

import os
import zlib
from pathlib import Path

from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.step.cleanup import unlink_owned_file, validated_step_subdir
from chipcompiler.data.step.spef import read_spef_text, resolve_spef
from chipcompiler.data.types import StepEnum, ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.path import path_is_within

from .spef_io import (
    RCX_SUMMARY_FILENAME,
    find_spef_files,
    load_rcx_summary,
    ordered_spefs,
    published_spefs,
    spef_candidates,
    verify_spef_against_summary,
)


def _workspace_rcx_dir(workspace: Workspace, step: WorkspaceStep, path: Path) -> Path:
    path_text = os.fspath(path)
    if path_text.startswith("/"):
        relative_path = path_text[1:]
        workspace_names = {
            Path(step.directory).name if step.directory else "",
            STEP_DIRECTORIES[StepEnum.RCX.value],
            f"{StepEnum.RCX.value.lower()}_{ToolName.ECC.value}",
        }
        if relative_path.split("/", 1)[0] in workspace_names:
            return workspace.directory / relative_path
    return Path(path_text)


def resolve_rcx_dirs(workspace: Workspace, step: EccStep) -> tuple[Path | None, Path | None]:
    """Resolve the RCX extraction data and output directories for a step."""
    if not step.data.dir or not step.output.dir:
        return None, None
    return (
        _workspace_rcx_dir(workspace, step, step.data.dir),
        _workspace_rcx_dir(workspace, step, step.output.dir),
    )


def published_rcx_summary_path(workspace: Workspace, step: WorkspaceStep) -> Path | None:
    """Keep the last successful summary outside the data tree erased by init_rcx."""
    if step.feature.dir:
        feature_dir = _workspace_rcx_dir(workspace, step, step.feature.dir)
    elif step.output.dir:
        feature_dir = _workspace_rcx_dir(workspace, step, step.output.dir).parent / "feature"
    else:
        return None
    return feature_dir / RCX_SUMMARY_FILENAME


def discard_rcx_summary(
    workspace: Workspace, step: WorkspaceStep, *, step_root: Path | None = None
) -> None:
    """Discard the published summary when its SPEFs are reset for a rerun."""
    root = step_root or step.directory
    if root is None or root.is_symlink() or not path_is_within(root, workspace.directory):
        return
    summary = published_rcx_summary_path(workspace, step)
    if summary is None:
        return
    feature_dir = validated_step_subdir(summary.parent, root)
    if feature_dir is not None:
        unlink_owned_file(summary, expected_parent=feature_dir)


def wipe_stale_spef_artifacts(data_dir: Path) -> None:
    writer = data_dir / "spef_writer"
    (writer / RCX_SUMMARY_FILENAME).unlink(missing_ok=True)
    for stale_path in spef_candidates(writer):
        stale_path.unlink(missing_ok=True)


def read_checked_spef_header(path: Path) -> str:
    """Verify compressed extraction output through its trailer using bounded memory."""
    # Compressed results must also decode with the RCX metrics reader.
    # Plain clock-tree headers historically tolerate non-UTF-8 comments.
    compressed = path.name.endswith(".gz")
    try:
        with read_spef_text(path, errors="strict" if compressed else "replace") as stream:
            header = stream.read(8192)
            if compressed:
                # A readable prefix does not validate the gzip CRC or original length.
                while stream.read(1024 * 1024):
                    pass
    except (OSError, EOFError, UnicodeError, zlib.error) as exc:
        raise ValueError(f"Unreadable SPEF artifact {path}: {exc}") from exc
    if not header:
        raise ValueError(f"Empty SPEF artifact {path}")
    return header


def checked_rcx_outputs(
    directory: Path | None, declared: list[Path], *, summary: Path | None = None
) -> list[Path]:
    """Check published files against the step declaration or its successful response."""
    if directory:
        from chipcompiler.data.handshake.codec import load_response
        from chipcompiler.data.handshake.messages import ResponseStatus
        from chipcompiler.data.types import AnalysisData

        response = load_response(directory.parent)
        files = published_spefs(directory)
        if response:
            accepted = response.outputs.get(AnalysisData.PARASITICS, ())
            if response.status != ResponseStatus.SUCCESS or set(files) != set(accepted):
                raise ValueError("RCX output differs from the successful worker response")
            declared = declared or list(accepted)
        if not declared:
            raise ValueError("No published RCX corner list")
    else:
        files = [resolve_spef(path) for path in declared]
    files = ordered_spefs(files, declared)
    entries = None
    if summary and (summary.exists() or summary.is_symlink()):
        entries = load_rcx_summary(summary)
        if entries.keys() != {path.name for path in files}:
            raise ValueError("RCX summary does not match the published SPEF set")
    for plan, path in zip(declared, files, strict=True):
        # Config paths under data/ declare logical corners. Worker output
        # paths are exact. Only old plain declarations can upgrade to gzip.
        exact = plan.parent == directory if directory else plan.suffix == ".gz"
        if exact and plan != path:
            raise ValueError("RCX publication format differs from the recorded output")
        if entries is None:
            read_checked_spef_header(path)
        else:
            verify_spef_against_summary(path, entries)
    return files


def copy_rcx_spef_outputs(workspace: Workspace, step: EccStep) -> bool:
    data_dir, output_dir = resolve_rcx_dirs(workspace, step)
    published_summary = published_rcx_summary_path(workspace, step)
    if data_dir is None or output_dir is None or published_summary is None:
        workspace.logger.error("RCX data or output directory is not configured")
        return False

    spef_writer_dir = data_dir / "spef_writer"
    if not spef_writer_dir.is_dir():
        workspace.logger.error("RCX extraction artifacts are missing: %s", spef_writer_dir)
        return False

    staged_summary = spef_writer_dir / RCX_SUMMARY_FILENAME
    declared_paths = [spef_path for spef_path in step.output.spef if spef_path]
    try:
        has_summary = staged_summary.exists() or staged_summary.is_symlink()
        sources = (
            spef_candidates(spef_writer_dir) if has_summary else find_spef_files(spef_writer_dir)
        )
        if not sources:
            raise ValueError("RCX extraction produced no SPEF artifacts to publish")
        sources = ordered_spefs(sources, declared_paths)
        if has_summary:
            entries = load_rcx_summary(staged_summary)
            if entries.keys() != {source.name for source in sources}:
                raise ValueError("RCX summary does not match the extracted SPEF set")
            for source in sources:
                verify_spef_against_summary(source, entries)
        else:
            for source in sources:
                read_checked_spef_header(source)
    except (ValueError, OSError, EOFError, zlib.error) as error:
        workspace.logger.error("Invalid RCX SPEF set: %s", error)
        return False
    outputs = {output_dir / source.name: source for source in sources}

    # A missing source means retire the previous artifact on commit, including
    # a stale summary when the native writer is a legacy version.
    changes: dict[Path, Path | None] = {published_summary: staged_summary if has_summary else None}
    changes.update(outputs)
    processed: dict[Path, Path | None] = {}
    try:
        for stale in spef_candidates(output_dir):
            changes.setdefault(stale, None)
        for target, source in changes.items():
            backup = None
            if target.is_symlink() or target.is_file():
                backup = target.with_name(f".{target.name}.prev")
                target.replace(backup)
            elif target.exists():
                raise OSError(f"Invalid RCX publication target: {target}")
            elif source is None:
                continue
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            processed[target] = backup
            if source is None:
                continue
            link_or_copy_atomic(source, target)
            if not target.is_file() or target.stat().st_size != source.stat().st_size:
                raise OSError(f"Missing or incomplete RCX artifact: {target}")
            workspace.logger.info("Copied RCX artifact %s to %s", source, target)
    except Exception as exc:
        for output_path, backup_path in reversed(processed.items()):
            if backup_path is not None:
                backup_path.replace(output_path)
            else:
                output_path.unlink(missing_ok=True)
        workspace.logger.error("Failed to publish RCX SPEF artifacts: %s", exc)
        return False

    # Cleanup failures cannot undo a committed publication.
    for path in (*processed.values(), *changes.values()):
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            workspace.logger.warning("Failed to remove RCX artifact %s: %s", path, exc)

    step.output.dir = output_dir
    if isinstance(step.output.spef, list):
        step.output.spef[:] = list(outputs)
    return True


def execution_rcx_config(config: Path, data_dir: Path, *, compress: bool) -> Path:
    from chipcompiler.utility import json_write

    if not config.is_file():
        return config
    payload = relocated_rcx_config(config)
    if compress:
        payload["compress_spef"] = True
    elif "compress_spef" in payload:
        del payload["compress_spef"]
    else:
        return config
    path = data_dir / "rcx_config.json"
    if not json_write(path, payload):
        raise OSError(f"Cannot publish RCX config: {path}")
    return path


def relocated_rcx_config(config: Path) -> dict:
    """Rebase process inputs before placing an execution copy under scratch."""
    from chipcompiler.utility import json_read_strict

    payload = json_read_strict(config)
    # iRCX uses std::filesystem::absolute(config).parent_path(), including
    # when the workspace config itself is a symlink to a shared template.
    base = config.absolute().parent
    for entry in (payload, *payload.get("corners", [])):
        for key in ("process_file", "captab_file", "mapping_file", "output"):
            if entry.get(key):
                entry[key] = str(base / entry[key])
    return payload
