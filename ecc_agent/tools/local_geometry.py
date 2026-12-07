"""Locate a saved geometry manifest and call the optional native probe."""

from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard

from .local_files import walk_files
from .local_project import LocalProject
from .runner import EccSubprocessRunner

_MANIFESTS = {"manifest.json", "geometry-manifest.json", "geometry.manifest"}


def geometry_probe(
    project: LocalProject,
    runner: EccSubprocessRunner,
    executable: str,
    args: Arguments,
) -> object:
    guard = PathGuard(project.path)
    if "manifestPath" in args:
        manifest = guard.resolve_unlinked(args["manifestPath"])
    elif workspace_id := args.get("workspaceId"):
        entry = project.entry(workspace_id)
        directory = guard.resolve_unlinked(entry["workspace_path"])
        if directory == project.path:
            raise ToolError("Workspace resolves to a protected project path")
        manifest = max(
            (path for path in walk_files(guard, directory) if path.name in _MANIFESTS),
            key=lambda path: (path.stat().st_mtime_ns, path),
            default=None,
        )
    else:
        raise ToolError("Provide manifestPath or workspaceId")
    if manifest is None or not manifest.is_file():
        raise ToolError("Geometry manifest not found")
    return runner.run(*_argv(manifest, args), command=(executable,))


def _argv(manifest: Path, args: Arguments) -> list[str]:
    argv = ["--manifest", str(manifest), "--json"]
    for key, flag in (
        ("name", "--name"),
        ("netName", "--net-name"),
        ("instanceName", "--instance-name"),
        ("pinName", "--pin-name"),
        ("layer", "--layer"),
    ):
        if key in args:
            value = str(args[key])
            if value.startswith("-"):
                argv.append(f"{flag}={value}")
            else:
                argv.extend((flag, value))
    for key, size in (("bbox", 4), ("point", 2)):
        if key in args:
            coordinates = args[key]
            if len(coordinates) != size or any(int(value) != value for value in coordinates):
                raise ToolError(f"{key} must contain {size} integer coordinates")
            argv.extend((f"--{key}", *(str(int(value)) for value in coordinates)))
    if "radius" in args:
        argv.extend(("--radius", str(args["radius"])))
    if args.get("nearest"):
        argv.append("--nearest")
    return argv
