"""Read-only queries over managed workspace declarations."""

from chipcompiler.cli.core.inputs import WorkspaceListInput
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.project.manifest import ManifestError, find_manifest, load_manifest


def list_workspaces(_command_input: WorkspaceListInput, ctx: CommandContext) -> CommandResult:
    if find_manifest(ctx.project_dir) is None:
        return CommandResult.err(
            [error_record("manifest_required", reason="No project.json", path=ctx.project_dir)]
        )
    try:
        manifest = load_manifest(ctx.project_dir)
    except ManifestError as exc:
        return CommandResult.err([error_record("manifest_invalid", reason=str(exc))])

    active = manifest.active_workspaces()
    default = active[0] if len(active) == 1 else None
    return CommandResult.ok(
        [
            {
                "workspace_id": entry.workspace_id,
                "status": entry.status,
                "path": entry.workspace_path,
                "active": entry.status != "archived",
                "default": entry is default,
            }
            for entry in manifest.workspaces
        ]
    )
