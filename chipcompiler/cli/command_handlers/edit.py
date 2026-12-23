import json
import sys
from pathlib import Path

from chipcompiler.cli.core.inputs import EditInput
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.utility.file import write_text_atomic


def _operation_patch(args):
    op = dict(args.operation)
    for key in ("points", "new_points", "at", "bbox", "new_bbox", "dx", "dy", "width", "new_width"):
        if key not in op:
            continue
        number = int if args.units == "dbu" else float
        if key in ("points", "new_points"):
            op[key] = [[number(n) for n in point.split(",")] for point in op[key].split()]
        elif key in ("at", "bbox", "new_bbox"):
            op[key] = [number(n) for n in op[key].split(",")]
        else:
            op[key] = number(op[key])
    if not op["op"].startswith("add_"):
        op["target"] = {
            key: op.pop(key) for key in ("net", "layer", "bbox", "shape_id") if key in op
        }
    return {"schema_version": 1, "units": args.units, "step": args.step, "ops": [op]}


def edit(args: EditInput, ctx: CommandContext) -> CommandResult:
    from chipcompiler.engine.workspace.edit import mutate, query
    from chipcompiler.engine.workspace.edit.engine import render_history
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError

    if ctx.manifest_error:
        return CommandResult.err([error_record("workspace_invalid", reason=ctx.manifest_error)])
    try:
        if args.action == "publish-routes":
            from chipcompiler.engine.workspace.edit.routes import publish_routes

            payload = sys.stdin.read(4097)
            if len(payload) > 4096:
                raise ValueError("Route publication request too large")
            return CommandResult.ok(
                [
                    publish_routes(
                        ctx.run_dir,
                        args.step,
                        json.loads(payload),
                        expected_revision=args.expected_revision,
                        command_id=args.command_id,
                        no_wait=args.no_wait,
                    )
                ]
            )
        patch = None
        if args.operation is not None:
            patch = _operation_patch(args)
        elif args.action in ("apply", "verify"):
            patch = json.loads(
                sys.stdin.read() if args.path == "-" else Path(args.path).read_text()
            )
        if args.action in ("apply", "reset", "undo"):
            result = mutate(
                ctx.run_dir,
                args.step,
                action=args.action,
                patch=patch,
                command_id=args.command_id,
                expected_revision=args.expected_revision,
                no_wait=args.no_wait,
                commit_step_output=args.commit_step_output,
            )
        elif args.action in ("inspect", "verify"):
            result = query(
                ctx.run_dir,
                args.step,
                action=args.action,
                patch=patch,
                net=args.net,
                domain=args.domain,
            )
        else:
            fmt, content = render_history(ctx.run_dir, args.step, args.fmt)
            if args.action == "export":
                write_text_atomic(Path(args.path), content)
                result = {"step": args.step, "output": args.path, "format": fmt}
            else:
                result = json.loads(content) if fmt == "json" else {"tcl": content}
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except (RuntimeError, OSError, ValueError) as exc:
        return CommandResult.err([error_record("layout_edit_failed", reason=str(exc))])
    return CommandResult.ok([result])
