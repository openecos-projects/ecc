"""Publication policy for RCX extraction artifacts.

iRCX writes extraction results to ``<data_dir>/spef_writer``. This module
resolves the RCX step directories, clears stale extraction artifacts before a
run, and publishes the fresh SPEF set to the step output directory
all-or-nothing: a failed pass restores the previously published SPEFs instead
of destroying them, and a successful pass leaves no backups behind.
"""

import os
import zlib
from pathlib import Path

from chipcompiler.data import EccStep, StepEnum, ToolName, Workspace
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.step.spef import read_spef_text, resolve_spef
from chipcompiler.utility.compressed_io import link_or_copy_atomic

from .spef_io import find_spef_files, is_spef_path, ordered_spefs, published_spefs


def _workspace_rcx_dir(path_text: str, workspace_dir: Path, step_directory: str) -> Path:
    if path_text.startswith("/"):
        relative_path = path_text[1:]
        workspace_names = {
            step_directory,
            STEP_DIRECTORIES[StepEnum.RCX.value],
            f"{StepEnum.RCX.value.lower()}_{ToolName.ECC.value}",
        }
        if relative_path.split("/", 1)[0] in workspace_names:
            return workspace_dir / relative_path
    return Path(path_text)


def resolve_rcx_dirs(workspace: Workspace, step: EccStep) -> tuple[Path | None, Path | None]:
    """Resolve the RCX extraction data and output directories for a step."""
    workspace_dir = workspace.directory

    data_dir_text = os.fspath(step.data.dir or "")
    output_dir_text = os.fspath(step.output.dir or "")
    if not data_dir_text or not output_dir_text:
        return None, None

    step_directory = Path(step.directory).name if step.directory else ""
    return (
        _workspace_rcx_dir(data_dir_text, workspace_dir, step_directory),
        _workspace_rcx_dir(output_dir_text, workspace_dir, step_directory),
    )


def wipe_stale_spef_artifacts(data_dir: Path) -> None:
    for stale_path in (data_dir / "spef_writer").glob("*.spef*"):
        if is_spef_path(stale_path):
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


def checked_rcx_outputs(directory: Path | None, declared: list[Path]) -> list[Path]:
    """Check published files against the step declaration or its successful response."""
    if directory:
        from chipcompiler.data.handshake import ResponseStatus, load_response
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
    for plan, path in zip(declared, files, strict=True):
        # Config paths under data/ declare logical corners. Worker output
        # paths are exact. Only old plain declarations can upgrade to gzip.
        exact = plan.parent == directory if directory else plan.suffix == ".gz"
        if exact and plan != path:
            raise ValueError("RCX publication format differs from the recorded output")
        read_checked_spef_header(path)
    return files


def copy_rcx_spef_outputs(workspace: Workspace, step: EccStep) -> bool:
    data_dir, output_dir = resolve_rcx_dirs(workspace, step)
    if data_dir is None or output_dir is None:
        workspace.logger.error("RCX data or output directory is not configured")
        return False

    spef_writer_dir = data_dir / "spef_writer"
    if not spef_writer_dir.is_dir():
        workspace.logger.error("RCX extraction artifacts are missing: %s", spef_writer_dir)
        return False

    declared_paths = [spef_path for spef_path in step.output.spef if spef_path]
    try:
        sources = ordered_spefs(find_spef_files(spef_writer_dir), declared_paths)
        for source in sources:
            read_checked_spef_header(source)
    except (ValueError, OSError, EOFError, zlib.error) as error:
        workspace.logger.error("Invalid RCX SPEF set: %s", error)
        return False
    output_paths = [output_dir / source.name for source in sources]

    if not output_paths:
        workspace.logger.error("RCX extraction produced no SPEF artifacts to publish")
        return False

    processed: list[tuple[Path, Path | None]] = []

    try:
        for stale in output_dir.glob("*.spef*"):
            if is_spef_path(stale) and stale not in output_paths:
                backup = stale.with_name(f".{stale.name}.prev")
                stale.replace(backup)
                processed.append((stale, backup))
        for output_path in output_paths:
            source_path = spef_writer_dir / output_path.name
            output_path.parent.mkdir(parents=True, exist_ok=True)
            backup_path = (
                output_path.with_name(f".{output_path.name}.prev") if output_path.exists() else None
            )
            if backup_path is not None:
                # Preserve the previously published SPEF so a failure later
                # in this pass can restore the last known-good artifact.
                output_path.replace(backup_path)
            processed.append((output_path, backup_path))
            link_or_copy_atomic(source_path, output_path)
            workspace.logger.info("Copied RCX SPEF %s to %s", source_path, output_path)

        for output_path in output_paths:
            if not (os.path.isfile(output_path) and os.path.getsize(output_path) > 0):
                raise OSError(f"Published RCX SPEF is missing or empty: {output_path}")
    except Exception as exc:
        # Publication is all-or-nothing: a failed pass restores the SPEFs it
        # replaced, removes the destinations it created, and drops partial
        # temporary copies, leaving the step outputs exactly as before.
        for output_path, backup_path in processed:
            if backup_path is not None:
                backup_path.replace(output_path)
            else:
                output_path.unlink(missing_ok=True)
        workspace.logger.error("Failed to publish RCX SPEF artifacts: %s", exc)
        return False

    # The pass is committed: drop the preserved copies so a successful rerun
    # does not accumulate a second SPEF set on disk. A removal failure must
    # not fail the already-published step, so it is only reported.
    for _output_path, backup_path in processed:
        if backup_path is not None:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError as exc:
                workspace.logger.warning("Failed to remove RCX SPEF backup: %s", exc)

    for source in sources:
        try:
            source.unlink(missing_ok=True)
        except OSError as exc:
            workspace.logger.warning("Failed to remove staged RCX SPEF %s: %s", source, exc)

    step.output.dir = output_dir
    if isinstance(step.output.spef, list):
        step.output.spef[:] = output_paths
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
        for key in ("process_file", "itf_file", "captab_file", "mapping_file", "output"):
            if entry.get(key):
                entry[key] = str(base / entry[key])
    return payload
