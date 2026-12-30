"""Launch the native Chip Viewer for a saved workspace geometry snapshot."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.discovery import resolve_workspace_path
from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_PATH
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.engine.workspace.geometry_materialize import materialize_step_geometry
from chipcompiler.tools.chip_viewer import viewer_candidates
from chipcompiler.tools.geometry import validate_manifest
from chipcompiler.utility.binary_v3_toc import BUNDLE_DOMAIN, PACK_DRC_POD, inspect_binary_v3

_STARTUP_CHECK_SECONDS = 0.8


def _read_flow_steps(workspace_dir: Path) -> list[dict]:
    flow_path = workspace_dir / "home" / "flow.json"
    if not flow_path.is_file():
        raise CommandError(
            [
                error_record(
                    "chipview_flow_unavailable",
                    reason=f"flow ledger is missing: {flow_path}",
                )
            ]
        )
    try:
        payload = json.loads(flow_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CommandError(
            [error_record("chipview_flow_unavailable", reason=f"flow ledger cannot be read: {exc}")]
        ) from exc
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        raise CommandError(
            [
                error_record(
                    "chipview_flow_unavailable",
                    reason=f"flow ledger has no steps list: {flow_path}",
                )
            ]
        )
    return [step for step in steps if isinstance(step, dict)]


def _step_matches(requested: str, name: str, tool: str, directory: str) -> bool:
    """The step's flow name or its directory (``<step>_<tool>``, as recorded) selects it."""
    requested = requested.strip()
    return bool(requested) and requested in {name, directory, f"{name}_{tool}"}


def _resolve_step_geometry(workspace_dir: Path, requested: str) -> dict:
    steps = _read_flow_steps(workspace_dir)

    for flow_step in steps:
        name = str(flow_step.get("name", "")).strip()
        tool = str(flow_step.get("tool", "")).strip()
        if not name or not tool:
            continue
        directory = recorded_step_directory(flow_step)
        if not _step_matches(requested, name, tool, directory):
            continue
        step_dir = workspace_dir / directory
        output_dir = step_dir / "output"
        return {
            "name": name,
            "tool": tool,
            "directory": step_dir,
            "output": output_dir,
            "eccdb": output_dir / "design.edb",
            "manifest": output_dir / GEOMETRY_MANIFEST_PATH,
            "drc_statis": step_dir / "analysis" / "drc_statis.csv",
            "map_root": step_dir / "feature",
        }

    available = [f"{step.get('name')} ({step.get('tool')})" for step in steps if step.get("name")]
    raise CommandError(
        [
            error_record(
                "chipview_step_not_found",
                step=requested,
                available=", ".join(available) or "(none)",
                reason="the requested step is not present in the workspace flow ledger",
            )
        ]
    )


def _manifest_failure(manifest: Path, reason: str) -> CommandResult:
    return CommandResult.err(
        [
            error_record(
                "chipview_geometry_invalid",
                manifest=str(manifest),
                reason=reason,
                remediation="rerun the selected flow step to regenerate its geometry snapshot",
            )
        ]
    )


def _validate_manifest(manifest: Path, *, require_drc: bool = False) -> dict[str, str]:
    if not manifest.is_file():
        raise CommandError.from_result(_manifest_failure(manifest, "geometry manifest is missing"))
    try:
        return validate_manifest(manifest, require_drc=require_drc)
    except (OSError, ValueError, RuntimeError) as exc:
        raise CommandError.from_result(_manifest_failure(manifest, str(exc))) from exc


def _resolve_viewer(env: dict[str, str]) -> tuple[Path, str]:
    candidates = viewer_candidates(env)
    for path, source in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path, source
    expected = (
        str(candidates[0][0]) if candidates else "<AppImage resources>/binaries/chip-viewer-native"
    )
    appimage = env.get("APPIMAGE", "").strip()
    appimage_detail = f" detected AppImage: {appimage}" if appimage else ""
    raise CommandError(
        [
            error_record(
                "chipview_viewer_unavailable",
                reason=(
                    "chip-viewer-native was not found or is not executable."
                    f"{appimage_detail} Expected: {expected}."
                    " Run this command from ECOS Studio's built-in terminal,"
                    " or set ECOS_CHIP_VIEWER_BIN to an executable chip-viewer-native path."
                ),
                remediation=(
                    "open the AppImage first and use its built-in terminal, or set "
                    "ECOS_CHIP_VIEWER_BIN"
                ),
            )
        ]
    )


def _require_display() -> None:
    if sys.platform != "linux" or any(
        os.environ.get(key) for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET")
    ):
        return
    raise CommandError(
        [
            error_record(
                "chipview_display_unavailable",
                reason="no Linux display environment was detected",
                remediation=(
                    "run ECOS Studio in a desktop session with DISPLAY or WAYLAND_DISPLAY set"
                ),
            )
        ]
    )


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return ""


def _launch_viewer(viewer: Path, args: list[str], workspace_dir: Path) -> dict:
    log_dir = workspace_dir / ".chip-viewer" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = log_dir / f"chipview-{os.getpid()}-{int(time.time())}.stdout.log"
        stderr_path = log_dir / f"chipview-{os.getpid()}-{int(time.time())}.stderr.log"
        stdout = stdout_path.open("ab")
        stderr = stderr_path.open("ab")
    except OSError as exc:
        raise CommandError([error_record("chipview_log_unavailable", reason=str(exc))]) from exc

    viewer_env = dict(os.environ)
    for key in ("ELECTRON_NO_ATTACH_CONSOLE", "ELECTRON_RUN_AS_NODE", "NODE_OPTIONS"):
        viewer_env.pop(key, None)
    try:
        process = subprocess.Popen(
            [str(viewer), *args],
            cwd=str(workspace_dir),
            env=viewer_env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
    except OSError as exc:
        stdout.close()
        stderr.close()
        raise CommandError(
            [
                error_record(
                    "chipview_launch_failed",
                    reason=str(exc),
                    viewer=str(viewer),
                    stderr_log=str(stderr_path),
                )
            ]
        ) from exc
    finally:
        stdout.close()
        stderr.close()

    deadline = time.monotonic() + _STARTUP_CHECK_SECONDS
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            detail = _tail(stderr_path)
            raise CommandError(
                [
                    error_record(
                        "chipview_launch_failed",
                        reason=f"Viewer exited during startup with code {code}",
                        viewer=str(viewer),
                        stderr_log=str(stderr_path),
                        stderr_tail=detail,
                    )
                ]
            )
        time.sleep(0.05)
    return {
        "pid": process.pid,
        "stdout_log": str(stdout_path),
        "stderr_log": str(stderr_path),
    }


@command_handler
def chipview(command_input, ctx: CommandContext) -> CommandResult:
    if sys.platform != "linux" and not command_input.materialize_only:
        return CommandResult.err(
            [
                error_record(
                    "chipview_platform_unsupported",
                    reason="Chip Viewer launching through ecc chipview currently requires Linux",
                )
            ]
        )
    if ctx.manifest_error:
        from chipcompiler.cli.core.records import manifest_error_record

        return CommandResult.err([manifest_error_record(ctx.manifest_error)])
    workspace_dir, error = resolve_workspace_path(
        command_input.workspace, ctx.project, ctx.run_id, ctx.run_dir
    )
    if error is not None:
        return CommandResult.err([error])
    assert workspace_dir is not None

    workspace = Path(workspace_dir)
    resolved = _resolve_step_geometry(workspace, command_input.step)
    bundle = resolved["eccdb"]
    manifest = resolved["manifest"]
    if command_input.materialize_only or (
        not bundle.is_file()
        and (not manifest.is_file() or manifest.with_name("headless.json").exists())
    ):
        try:
            result = materialize_step_geometry(workspace, resolved["name"])
        except (OSError, ValueError, RuntimeError) as exc:
            return _manifest_failure(bundle if bundle.is_file() else manifest, str(exc))
        if command_input.materialize_only:
            return CommandResult.ok([result])
        resolved = _resolve_step_geometry(workspace, resolved["name"])
        bundle = resolved["eccdb"]
        manifest = resolved["manifest"]

    if bundle.is_symlink():
        return _manifest_failure(bundle, "Unsafe ECCDB snapshot")
    if bundle.is_file():
        try:
            toc = inspect_binary_v3(bundle)
        except (OSError, ValueError) as exc:
            return _manifest_failure(bundle, str(exc))
        embedded_drc = toc.domain == BUNDLE_DOMAIN and toc.has_chunk(PACK_DRC_POD)
        drc_data = None if embedded_drc else resolved["map_root"] / "drc.step.json"
        args = ["--eccdb", str(bundle), "--mode", "view"]
        artifact = {"eccdb": str(bundle)}
    else:
        fields = _validate_manifest(
            manifest, require_drc=resolved["name"].lower().startswith("drc")
        )
        drc_data = manifest.parent / fields["drc"] if "drc" in fields else None
        args = ["--manifest", str(manifest), "--mode", "view"]
        artifact = {"manifest": str(manifest)}

    viewer, viewer_source = _resolve_viewer(dict(os.environ))
    _require_display()

    step_dir = resolved["directory"]
    features = resolved["map_root"]
    name = resolved["name"].lower()
    sidecars = []
    if name.startswith("drc"):
        if drc_data:
            sidecars.append(("--drc-data", drc_data))
        sidecars.append(("--drc-statis", resolved["drc_statis"]))
    elif name == "antenna_check":
        for filename in ("antenna_check.step.json", "antennaCheck.step.json"):
            if (features / filename).is_file():
                sidecars.append(("--antenna-data", features / filename))
                break
        sidecars.append(("--antenna-statis", step_dir / "analysis" / "antenna_statis.csv"))
    elif name == "lvs":
        sidecars.append(("--lvs-data", features / "lvs.step.json"))
    for flag, path in sidecars:
        if path.is_file() and path.resolve().is_relative_to(step_dir.resolve()):
            args.extend([flag, str(path)])
    if features.is_dir():
        args.extend(["--map-root", str(features)])
        if name == "sta":
            args.extend(["--sta-feature-dir", str(features)])

    launch = _launch_viewer(viewer, args, workspace)
    return CommandResult.ok(
        [
            {
                "chipview": "started",
                "status": "started",
                "workspace": str(workspace),
                "step": resolved["name"],
                **artifact,
                "viewer": str(viewer),
                "viewer_source": viewer_source,
                **launch,
            }
        ]
    )
