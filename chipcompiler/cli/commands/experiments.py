import json
import tarfile
import time
from pathlib import Path
from typing import Annotated

import typer

from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.experiments.operations import (
    UnknownSweepParameterError,
    compare_sweep,
    create_sweep,
    export_package,
    export_sweep,
    load_json,
    package_file_matches,
    package_report,
    parse_parameters,
    project_path,
    read_package,
    run_sweep,
    select_experiment_workspace,
    sweep_matrix,
    sweep_root,
    verify_package,
    verify_sweep,
)

reproducible_app = create_app(help="Export and verify reproducible ECC evidence packages")
sweep_app = create_app(help="Run deterministic parameter sweeps")
explore_app = create_app(help="Rank and select sweep candidates")
diagnose_app = create_app(help="Diagnose workspace flow, checklist, QoR, and recovery actions")


def _echo_error(message: str, *, json_output: bool = False, code: str = "error") -> None:
    if json_output:
        typer.echo(
            json.dumps(
                {"status": "error", "error": code, "reason": message}, indent=2, sort_keys=True
            )
        )
    else:
        typer.echo(message, err=True)


@diagnose_app.command("run")
def diagnose_run(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    workspace: Annotated[str | None, typer.Option("--workspace")] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    bundle: Annotated[Path | None, typer.Option("--bundle")] = None,
) -> None:
    _diagnose(project, workspace, bundle, json_output=json_output, allow_project=False)


def _diagnose(
    project: str | None,
    workspace: str | None,
    bundle: Path | None,
    *,
    json_output: bool,
    allow_project: bool,
) -> None:
    from chipcompiler.cli.command_handlers.diagnostics import inspection
    from chipcompiler.cli.core.inputs import WorkspaceCheckInput, output_options, project_options
    from chipcompiler.cli.core.invocation import build_context
    from chipcompiler.cli.rendering.diagnostic import display
    from chipcompiler.diagnostics.workflows.aggregate import aggregate, project_diagnosis
    from chipcompiler.project.records.import_journal import read_without_recovery

    with read_without_recovery():
        root = project_path(project)
        ctx = build_context(
            WorkspaceCheckInput(output_options(), project_options(str(root)), workspace)
        )
        reason = ctx.manifest_error
        project_only = bool(
            allow_project and not workspace and reason and reason.startswith("workspace_required:")
        )
        if reason and not project_only:
            _echo_error(reason, json_output=json_output, code=reason.partition(":")[0])
            raise typer.Exit(1)
        try:
            result = (
                project_diagnosis(ctx, bundle)
                if project_only
                else aggregate(ctx, bundle, inspection=inspection())
            )
        except (OSError, ValueError) as exc:
            _echo_error(str(exc), json_output=json_output, code="diagnose_failed")
            raise typer.Exit(1) from exc
    display(result, json_output=json_output)
    if result["status"] in {"failed", "blocked"}:
        raise typer.Exit(6)


@diagnose_app.callback(invoke_without_command=True, no_args_is_help=False)
def diagnose(
    ctx: typer.Context,
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    workspace: Annotated[str | None, typer.Option("--workspace")] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    bundle: Annotated[Path | None, typer.Option("--bundle")] = None,
) -> None:
    if ctx.invoked_subcommand is None:
        _diagnose(project, workspace, bundle, json_output=json_output, allow_project=True)


@reproducible_app.command("export")
def reproducible_export(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    workspace: Annotated[str | None, typer.Option("--workspace")] = None,
    output: Annotated[str, typer.Option("--output")],
) -> None:
    try:
        root = project_path(project)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    workspace_name, workspace_dir, reason = select_experiment_workspace(root, workspace)
    if reason is not None:
        typer.echo(reason, err=True)
        raise typer.Exit(1)
    if workspace_dir is None:
        workspace_dir = (root / workspace_name).resolve()
    try:
        output_path = Path(output).expanduser()
        if not output_path.is_absolute():
            output_path = Path.cwd() / output_path
        result = export_package(root, workspace_dir, output_path.resolve())
        typer.echo(json.dumps(result, sort_keys=True))
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc


@reproducible_app.command("inspect")
def reproducible_inspect(
    *,
    package: Annotated[str, typer.Option("--package")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
    files: Annotated[bool, typer.Option("--files")] = False,
    file_type: Annotated[
        str, typer.Option("--type", help="all, rtl, config, flow, checklist, or signoff")
    ] = "all",
) -> None:
    try:
        with read_package(Path(package)) as (_archive, manifest):
            if files:
                raw_files = manifest.get("files", [])
                if not isinstance(raw_files, list):
                    raise ValueError("manifest: files must be a list")
                payload = [
                    entry["path"]
                    for entry in raw_files
                    if isinstance(entry, dict)
                    and isinstance(entry.get("path"), str)
                    and package_file_matches(entry["path"], file_type)
                ]
            else:
                payload = manifest
            typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    except (OSError, ValueError, tarfile.TarError) as exc:
        _echo_error(str(exc), json_output=json_output, code="invalid_package")
        raise typer.Exit(2) from exc


@reproducible_app.command("verify")
def reproducible_verify(
    *,
    package: Annotated[str, typer.Option("--package")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        result = verify_package(Path(package))
    except (OSError, ValueError, tarfile.TarError) as exc:
        _echo_error(str(exc), json_output=json_output, code="invalid_package")
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, sort_keys=True))
    if result["status"] != "pass":
        raise typer.Exit(6)


@reproducible_app.command("report")
def reproducible_report(
    *,
    package: Annotated[str, typer.Option("--package")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    try:
        result = package_report(Path(package))
    except (OSError, ValueError, tarfile.TarError) as exc:
        _echo_error(str(exc), json_output=json_output, code="invalid_package")
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(result, indent=2, sort_keys=True))
    else:
        typer.echo(f"package: {result['kind']} schema={result['schema_version']}")
        typer.echo(f"files: {result['file_count']} total_bytes={result['total_bytes']}")
        typer.echo(f"fingerprint: {result['file_fingerprint']}")
        typer.echo(f"verification: {result['verification']['status']}")
        typer.echo(
            f"inputs: {len(result.get('inputs', {}))} "
            f"design_inputs: {len(result.get('design_inputs', {}))}"
        )
        runtime = result.get("runtime", {})
        typer.echo(
            f"ecc: {runtime.get('ecc', 'unknown')} "
            f"pdk: {runtime.get('pdk', {}).get('name', 'unknown')}"
        )
        summary = result.get("summary", {})
        typer.echo(
            f"flow: {summary.get('flow_status', 'unknown')} "
            f"checklist: {summary.get('checklist_status', 'unknown')} "
            f"qor: {summary.get('qor', 'unknown')} "
            f"violations: {summary.get('violation_count', 'unknown')}"
        )
    if result["verification"]["status"] != "pass":
        raise typer.Exit(6)


def _sweep_root(project: Path, name: str) -> Path:
    try:
        return sweep_root(project, name)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _compare_sweep(project: Path, name: str) -> list[dict]:
    try:
        return compare_sweep(project, name)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@sweep_app.command("create")
def sweep_create(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    param: Annotated[list[str], typer.Option("--param")],
) -> None:
    try:
        result = create_sweep(project_path(project), name, parse_parameters(param))
    except UnknownSweepParameterError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, indent=2, sort_keys=True))


@sweep_app.command("show")
def sweep_show(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    payload = load_json(_sweep_root(project_path(project), name) / "sweep.json")
    if payload is None:
        raise typer.BadParameter(f"sweep does not exist: {name}")
    typer.echo(json.dumps(payload, indent=2, sort_keys=True))


@sweep_app.command("list")
def sweep_list(*, project: Annotated[str | None, typer.Option("--project")] = None) -> None:
    root = project_path(project) / "experiments"
    result = (
        [item.name for item in sorted(root.iterdir()) if (item / "sweep.json").exists()]
        if root.exists()
        else []
    )
    typer.echo(json.dumps(result))


@sweep_app.command("run")
def sweep_run(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    max_candidates: Annotated[int | None, typer.Option("--max-candidates", min=1)] = None,
) -> None:
    try:
        result = run_sweep(project_path(project), name, max_candidates)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, indent=2, sort_keys=True))


@sweep_app.command("compare")
def sweep_compare(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    rows = _compare_sweep(project_path(project), name)
    if json_output:
        typer.echo(json.dumps(sweep_matrix(rows), indent=2, sort_keys=True))
        return
    typer.echo("candidate | flow | steps | checklist | violations | qor | exit | parameters")
    typer.echo("----------|------|-------|-----------|-------------|-----|------|-----------")
    for row in sweep_matrix(rows):
        parameters = ",".join(f"{key}={value}" for key, value in row["parameters"].items())
        typer.echo(
            f"{row['candidate']} | {row['flow']} | {row['steps'] or '-'} | "
            f"{row['checklist'] or '-'} | {row['violations']} | {row['qor']} | "
            f"{row['exit_code']} | {parameters}"
        )


@sweep_app.command("verify")
def sweep_verify(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
) -> None:
    try:
        result = verify_sweep(project_path(project), name)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(result, indent=2, sort_keys=True))
    if result["status"] != "pass":
        raise typer.Exit(6)


@explore_app.command("rank")
def explore_rank(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
) -> None:
    typer.echo(json.dumps(_compare_sweep(project_path(project), name), indent=2, sort_keys=True))


@explore_app.command("export")
def explore_export(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    format_name: Annotated[str, typer.Option("--format", help="json, csv, or markdown")] = "json",
    output: Annotated[str | None, typer.Option("--output")] = None,
) -> None:
    try:
        content = export_sweep(compare_sweep(project_path(project), name), format_name)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if output:
        Path(output).write_text(content)
        typer.echo(
            json.dumps(
                {"status": "success", "format": format_name, "output": str(Path(output).resolve())}
            )
        )
    else:
        typer.echo(content, nl=False)


@explore_app.command("promote")
def explore_promote(
    *,
    project: Annotated[str | None, typer.Option("--project")] = None,
    name: Annotated[str, typer.Option("--name")],
    candidate: Annotated[str | None, typer.Option("--candidate")] = None,
    pareto: Annotated[bool, typer.Option("--pareto")] = False,
    objectives: Annotated[list[str] | None, typer.Option("--objective")] = None,
    weights: Annotated[str | None, typer.Option("--weights")] = None,
) -> None:
    if pareto:
        from chipcompiler.cli.experiments.pareto import select_front, sweep_pareto

        try:
            project_root = project_path(project)
            report = sweep_pareto(project_root, name, objectives or [])
            selected = select_front(report, candidate, weights)
            report["selection"] = {"candidate": selected, "weights": weights}
            root = sweep_root(project_root, name)
            (root / "pareto.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
            if selected:
                (root / "winner.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "candidate": selected,
                            "selected_at": time.time(),
                            "selection": "pareto",
                            "weights": weights,
                        },
                        indent=2,
                    )
                    + "\n"
                )
            typer.echo(json.dumps(report, sort_keys=True))
            if not report["front"]:
                raise typer.Exit(7)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        return
    if not candidate or objectives or weights:
        raise typer.BadParameter("Use --candidate, or --pareto with --objective")
    root = _sweep_root(project_path(project), name)
    if not (root / "sweep.json").exists():
        raise typer.BadParameter(f"sweep does not exist: {name}")
    results = load_json(root / "results.json", {"results": []}).get("results", [])
    selected = next((row for row in results if row.get("id") == candidate), None)
    if selected is None:
        raise typer.BadParameter(f"candidate does not exist or has not run: {candidate}")
    if selected.get("status") != "passed":
        raise typer.BadParameter(f"only passed candidates can be promoted: {candidate}")
    payload = {"schema_version": 1, "candidate": candidate, "selected_at": time.time()}
    (root / "winner.json").write_text(json.dumps(payload, indent=2) + "\n")
    typer.echo(json.dumps(payload, sort_keys=True))
