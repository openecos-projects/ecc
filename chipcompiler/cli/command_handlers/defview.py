"""Generate a read-only layout-view snapshot from a DEF in a Workspace."""

import os
from pathlib import Path

from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.discovery import resolve_loaded_workspace
from chipcompiler.data import StepEnum
from chipcompiler.tools.ecc import build_step
from chipcompiler.tools.ecc.defview import run_defview
from chipcompiler.utility.log import capture_stdio_to_file


def _defview_failure(reason: str, **fields) -> CommandError:
    return CommandError([error_record("defview_failed", reason=reason, **fields)])


@command_handler
def defview(command_input, ctx: CommandContext) -> CommandResult:
    """Load a standalone DEF and publish geometry under ``<workspace>/defview``."""
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    if failure is not None:
        return failure
    assert workspace is not None

    def_path = Path(command_input.def_path).expanduser()
    if not def_path.is_file():
        raise _defview_failure(f"DEF input does not exist: {def_path}", def_path=str(def_path))
    def_path = def_path.resolve()

    step_directory = Path(workspace.directory) / StepEnum.DEFVIEW.value
    step = build_step(
        workspace,
        StepEnum.DEFVIEW.value,
        input_def=def_path,
        input_verilog=None,
        output_def=step_directory / "output" / "defview.def",
        step_directory=step_directory,
    )
    Path(step.output.dir or step_directory / "output").mkdir(parents=True, exist_ok=True)
    Path(step.data.dir or step_directory / "data").mkdir(parents=True, exist_ok=True)

    # The native reader logs straight to file descriptor 1. Collect that in the
    # step log, as a flow step does, so stdout carries only the command result.
    log_file = Path(step.log.file or step_directory / "log" / "defview.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        with capture_stdio_to_file(log_file):
            generated = run_defview(workspace=workspace, step=step)
    except Exception as exc:
        raise _defview_failure(
            f"ECC could not read the selected DEF: {exc}",
            def_path=str(def_path),
            output=str(step.output.geometry or ""),
            log=str(log_file),
        ) from exc

    if not generated:
        raise _defview_failure(
            "ECC could not generate a geometry snapshot from the selected DEF",
            def_path=str(def_path),
            output=str(step.output.geometry or ""),
            log=str(log_file),
        )

    manifest = step.output.geometry_manifest
    bundle = Path(step.output.db) if step.output.db else None
    if bundle is not None and bundle.is_file():
        artifact = {"eccdb": str(bundle)}
    elif manifest is not None and manifest.is_file():
        artifact = {"geometry_manifest": str(manifest)}
    else:
        raise _defview_failure(
            "geometry manifest was not generated",
            def_path=str(def_path),
            output=str(step.output.geometry or ""),
        )

    launch = {}
    if command_input.launch:
        from .chipview import _launch_viewer, _require_display, _resolve_viewer

        viewer, source = _resolve_viewer(dict(os.environ))
        _require_display()
        flag, path = ("--eccdb", bundle) if "eccdb" in artifact else ("--manifest", manifest)
        launch = {
            "viewer": str(viewer),
            "viewer_source": source,
            **_launch_viewer(
                viewer, [flag, str(path), "--mode", "view"], Path(workspace.directory)
            ),
        }
    return CommandResult.ok(
        [
            {
                "kind": "defview",
                "status": "success",
                "workspace": str(workspace.directory),
                "def_path": str(def_path),
                "directory": str(step.directory),
                "geometry": str(step.output.geometry or ""),
                **artifact,
                **launch,
                "image": str(step.output.image or ""),
                "log": str(log_file),
            }
        ]
    )
