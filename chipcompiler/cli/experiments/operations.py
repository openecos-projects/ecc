import csv
import difflib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from chipcompiler.analysis.diagnostics.workspace import (
    diagnose_workspace as diagnose_workspace,
)
from chipcompiler.analysis.diagnostics.workspace import (
    load_json as load_json,
)
from chipcompiler.analysis.diagnostics.workspace import (
    workspace_path as workspace_path,
)
from chipcompiler.cli.experiments.archive import (
    _SHA256 as _SHA256,
)
from chipcompiler.cli.experiments.archive import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from chipcompiler.cli.experiments.archive import (
    _first_number as _first_number,
)
from chipcompiler.cli.experiments.archive import (
    _valid_file_entries as _valid_file_entries,
)
from chipcompiler.cli.experiments.archive import (
    dump_json as dump_json,
)
from chipcompiler.cli.experiments.archive import (
    export_package as export_package,
)
from chipcompiler.cli.experiments.archive import (
    package_file_matches as package_file_matches,
)
from chipcompiler.cli.experiments.archive import (
    package_report as package_report,
)
from chipcompiler.cli.experiments.archive import (
    payload_fingerprint as payload_fingerprint,
)
from chipcompiler.cli.experiments.archive import (
    read_package as read_package,
)
from chipcompiler.cli.experiments.archive import (
    runtime_versions as runtime_versions,
)
from chipcompiler.cli.experiments.archive import (
    summarize_evidence as summarize_evidence,
)
from chipcompiler.cli.experiments.archive import (
    verify_package as verify_package,
)
from chipcompiler.cli.experiments.candidate_evidence import normalized_step_statuses
from chipcompiler.data.artifacts.identity import (
    design_input_fingerprints as design_input_fingerprints,
)
from chipcompiler.data.artifacts.identity import (
    file_fingerprint as file_fingerprint,
)
from chipcompiler.data.artifacts.identity import (
    safe_relative as safe_relative,
)
from chipcompiler.data.parameter_schema import is_known_key, list_schemas
from chipcompiler.project.records.manifest import CONFIG_FILENAME, MANIFEST_FILENAME

_SWEEP_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")
# The name becomes one directory; a path component holds 255 bytes.
_MAX_SWEEP_NAME_LENGTH = 200


def project_path(value: str | None) -> Path:
    path = Path(value or os.getcwd()).expanduser().resolve()
    if path.is_file():
        path = path.parent
    for candidate in (path, *path.parents):
        if (candidate / MANIFEST_FILENAME).exists() or (candidate / CONFIG_FILENAME).exists():
            return candidate
    return path


def select_experiment_workspace(
    project: Path, selector: str | None
) -> tuple[str, Path | None, str | None]:
    """Select the workspace an experiment command reads: (name, directory, error).

    Used by ``diagnose run`` (#396) and ``reproducible export`` (#418). A
    manifest project uses the same selection rules as ``status`` and
    ``check``: an omitted selector picks the only active workspace, an id
    resolves to its declared directory, an absolute path must be declared,
    and an unreadable manifest is an error. The error text is "kind: reason".
    Other projects keep the directory convention ``<project>/<name>``.
    """
    from chipcompiler.cli.core.invocation import _resolve_manifest_workspace
    from chipcompiler.cli.project.workspace_location import (
        WorkspacePathError,
        canonical_explicit_workspace_path,
    )
    from chipcompiler.project.records.manifest import ManifestError, classify_project

    if classify_project(str(project)) != "manifest":
        return selector or "default", None, None
    name, declared_path = selector, None
    if selector is not None and os.path.isabs(selector):
        try:
            declared_path = canonical_explicit_workspace_path(selector, str(project))
        except WorkspacePathError as exc:
            return selector, None, f"{exc.code}: {exc}"
        name = os.path.basename(declared_path)
    try:
        directory, workspace_id, error = _resolve_manifest_workspace(
            str(project),
            name,
            allow_create=False,
            workspace_path=declared_path,
            path_selector=declared_path is not None,
        )
    except ManifestError as exc:
        return selector or "default", None, f"manifest_invalid: {exc}"
    return workspace_id or selector or "default", Path(directory), error


class UnknownSweepParameterError(ValueError):
    """A sweep plan names a parameter that is not in the parameter registry."""


def check_sweep_parameter_names(parameters: dict[str, list[str]]) -> None:
    """Reject parameter names that ``ecc run --set`` would not accept (#395)."""
    unknown = sorted(key for key in parameters if not is_known_key(key))
    if not unknown:
        return
    known = [schema.param for schema in list_schemas()]
    messages = []
    for key in unknown:
        close = difflib.get_close_matches(key, known, n=3)
        hint = f" (did you mean: {', '.join(close)}?)" if close else ""
        messages.append(f"unknown_parameter: {key}{hint}")
    messages.append("Run 'ecc param list' to see valid parameter names.")
    raise UnknownSweepParameterError("\n".join(messages))


def parse_parameters(values: list[str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"parameter must be KEY=VALUE[,VALUE]: {value}")
        key, raw = value.split("=", 1)
        choices = [item for item in raw.split(",") if item]
        if not key or not choices:
            raise ValueError(f"parameter must have a key and values: {value}")
        result[key] = choices
    if not result:
        raise ValueError("at least one --param is required")
    return result


def sweep_root(project: Path, name: str) -> Path:
    """Return ``<project>/experiments/<name>`` for a sweep name.

    A sweep name is a plain identifier. Path separators, ``..`` and absolute
    paths are rejected so a sweep can never live outside the project (#394).
    """
    if not _SWEEP_NAME.fullmatch(name):
        raise ValueError(
            f"invalid sweep name: {name!r} "
            "(use letters, digits, '_', '-' or '.'; it must not start with '.')"
        )
    if len(name) > _MAX_SWEEP_NAME_LENGTH:
        raise ValueError(
            f"invalid sweep name: {len(name)} characters long "
            f"(at most {_MAX_SWEEP_NAME_LENGTH} are allowed)"
        )
    return project / "experiments" / name


def create_sweep(project: Path, name: str, parameters: dict[str, list[str]]) -> dict[str, Any]:
    root = sweep_root(project, name)
    if root.exists():
        raise ValueError(f"sweep already exists: {name}")
    check_sweep_parameter_names(parameters)
    keys = sorted(parameters)
    candidates = [
        {"id": f"candidate_{index:04d}", "parameters": dict(zip(keys, values, strict=True))}
        for index, values in enumerate(itertools.product(*(parameters[key] for key in keys)), 1)
    ]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "parameters": parameters,
        "candidates": candidates,
        "created_at": int(time.time()),
    }
    payload["plan_fingerprint"] = payload_fingerprint(
        {key: value for key, value in payload.items() if key != "created_at"}
    )
    dump_json(root / "sweep.json", payload)
    return payload


def sweep_result(project: Path, name: str) -> Path:
    return sweep_root(project, name) / "results.json"


def verify_sweep(project: Path, name: str) -> dict[str, Any]:
    root = sweep_root(project, name)
    plan = load_json(root / "sweep.json")
    errors: list[str] = []
    if not isinstance(plan, dict):
        return {"status": "fail", "sweep": name, "errors": ["missing or invalid sweep.json"]}
    expected_fingerprint = payload_fingerprint(
        {key: value for key, value in plan.items() if key not in {"created_at", "plan_fingerprint"}}
    )
    if plan.get("plan_fingerprint") != expected_fingerprint:
        errors.append("plan_fingerprint mismatch")
    candidates = {
        item.get("id"): item
        for item in plan.get("candidates", [])
        if isinstance(item, dict) and item.get("id")
    }
    results_payload = load_json(root / "results.json")
    results = results_payload.get("results", []) if isinstance(results_payload, dict) else []
    result_ids: set[str] = set()
    for result in results:
        candidate_id = result.get("id") if isinstance(result, dict) else None
        if not candidate_id or candidate_id in result_ids:
            errors.append(f"invalid or duplicate result: {candidate_id or 'unknown'}")
            continue
        result_ids.add(candidate_id)
        candidate = candidates.get(candidate_id)
        if candidate is None:
            errors.append(f"result not in plan: {candidate_id}")
            continue
        if result.get("parameters") != candidate.get("parameters"):
            errors.append(f"parameters mismatch: {candidate_id}")
        workspace = Path(result.get("workspace", ""))
        if not workspace.is_dir():
            errors.append(f"workspace missing: {candidate_id}")
    for candidate_id in candidates:
        if candidate_id not in result_ids:
            errors.append(f"result missing: {candidate_id}")
    return {
        "status": "pass" if not errors else "fail",
        "sweep": name,
        "candidate_count": len(candidates),
        "result_count": len(results),
        "errors": errors,
    }


def compare_sweep(project: Path, name: str) -> list[dict[str, Any]]:
    payload = load_json(sweep_result(project, name), {"results": []})
    rows = payload.get("results", [])
    order = {"passed": 0, "success": 0, "blocked": 1, "failed": 2, "unknown": 3}
    return sorted(
        rows,
        key=lambda row: (
            order.get(str(row.get("status", "unknown")), 3),
            -(score if isinstance(score := row.get("qor_score"), (int, float)) else float("-inf")),
        ),
    )


def sweep_matrix(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matrix = []
    for row in rows:
        steps = row.get("step_statuses", [])
        matrix.append(
            {
                "candidate": row.get("id", "unknown"),
                "parameters": row.get("parameters", {}),
                "flow": row.get("status", "unknown"),
                "steps": ";".join(
                    f"{step.get('name')}={step.get('status', 'unknown')}" for step in steps
                ),
                "checklist": ";".join(
                    f"{step.get('name')}={step.get('checklist', 'unknown')}" for step in steps
                ),
                "violations": row.get("violation_count", "unknown"),
                "qor": row.get("qor_score", "unknown"),
                "exit_code": row.get("exit_code", "unknown"),
            }
        )
    return matrix


def export_sweep(rows: list[dict[str, Any]], fmt: str) -> str:
    matrix = sweep_matrix(rows)
    if fmt == "json":
        return json.dumps(matrix, indent=2, sort_keys=True)
    columns = (
        "candidate",
        "flow",
        "steps",
        "checklist",
        "violations",
        "qor",
        "exit_code",
        "parameters",
    )
    if fmt == "csv":
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in matrix:
            writer.writerow(
                [
                    ",".join(f"{key}={value}" for key, value in row["parameters"].items())
                    if column == "parameters"
                    else row[column]
                    for column in columns
                ]
            )
        return stream.getvalue()
    if fmt == "markdown":
        lines = [
            "| " + " | ".join(columns) + " |",
            "| " + " | ".join("---" for _ in columns) + " |",
        ]
        for row in matrix:
            values = {
                **row,
                "parameters": ", ".join(
                    f"{key}={value}" for key, value in row["parameters"].items()
                ),
            }
            lines.append("| " + " | ".join(str(values[column]) for column in columns) + " |")
        return "\n".join(lines) + "\n"
    raise ValueError(f"unsupported export format: {fmt}")


def _json_command(project: Path, workspace: Path, command: str) -> tuple[int, Any]:
    command_line = (
        [sys.argv[0]]
        if getattr(sys, "frozen", False)
        else [sys.executable, "-m", "chipcompiler.cli.main"]
    )
    completed = subprocess.run(
        [
            *command_line,
            *command.split(),
            "--project",
            str(project),
            "--workspace",
            str(workspace),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return completed.returncode, json.loads(completed.stdout)
    except json.JSONDecodeError:
        return completed.returncode, None


def collect_candidate_evidence(project: Path, workspace: Path, exit_code: int) -> dict[str, Any]:
    flow = load_json(workspace / "home" / "flow.json", {}) or {}
    status_code, status_payload = _json_command(project, workspace, "status")
    signoff_code, signoff_payload = _json_command(project, workspace, "signoff check")
    step_statuses = normalized_step_statuses(flow, status_payload)
    blocked = any(
        step["status"] == "blocked" or step["checklist"] == "blocked" for step in step_statuses
    )
    summary = status_payload[0] if isinstance(status_payload, list) and status_payload else None
    unsettled = isinstance(summary, dict) and (
        summary.get("status") in {"running", "orphaned", "missing", "corrupt"}
        or summary.get("run_state") not in {None, "idle"}
    )
    if blocked:
        status = "blocked"
    elif exit_code != 0 or signoff_code not in {0, 7}:
        status = "failed"
    elif (
        unsettled
        or not step_statuses
        or any(step["status"] not in {"success", "passed"} for step in step_statuses)
    ):
        status = "unknown"
    else:
        status = "passed"
    qor_score = None
    for report in workspace.rglob("*.json"):
        qor_score = _first_number(load_json(report), {"qor_score", "score", "ppa_score"})
        if qor_score is not None:
            break
    violation_count = _first_number(
        signoff_payload, {"violation_count", "violations", "error_count"}
    )
    return {
        "status": status,
        "step_statuses": step_statuses,
        "qor_score": qor_score,
        "violation_count": int(violation_count) if violation_count is not None else "unknown",
        "signoff_exit_code": signoff_code,
        "workspace_status_exit_code": status_code,
    }


def run_sweep(project: Path, name: str, max_candidates: int | None) -> dict[str, Any]:
    root = sweep_root(project, name)
    plan = load_json(root / "sweep.json")
    if not plan:
        raise ValueError(f"sweep does not exist: {name}")
    candidates = plan["candidates"][:max_candidates]
    previous = load_json(sweep_result(project, name), {"results": []}) or {}
    previous_results = {
        row.get("id"): row for row in previous.get("results", []) if isinstance(row, dict)
    }
    results = []
    for candidate in candidates:
        candidate_root = root / "candidates" / candidate["id"]
        candidate_project = candidate_root / "project"
        if not candidate_project.exists():

            def ignore(source: str, names: list[str]) -> set[str]:
                return {
                    item
                    for item in names
                    if item in {"experiments", ".git"}
                    or item.endswith(".lock")
                    or item.startswith("ws_")
                }

            shutil.copytree(project, candidate_project, ignore=ignore)
            manifest_path = candidate_project / MANIFEST_FILENAME
            if manifest_path.is_file():
                manifest = load_json(manifest_path)
                if isinstance(manifest, dict) and manifest:
                    manifest["root_path"] = str(candidate_project)
                    manifest["workspaces"] = []
                    manifest["runtime_processes"] = {}
                    dump_json(manifest_path, manifest)
        workspace = candidate_project / candidate["id"]
        existing = previous_results.get(candidate["id"])
        if (
            existing
            and existing.get("status") in {"passed", "blocked", "failed", "unknown"}
            and workspace.exists()
        ):
            results.append(existing)
            continue
        command_line = (
            [sys.argv[0]]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-m", "chipcompiler.cli.main"]
        )
        command = [
            *command_line,
            "run",
            "--project",
            str(candidate_project),
            "--workspace",
            str(workspace),
        ]
        for key, value in candidate["parameters"].items():
            command.extend(["--set", f"{key}={value}"])
        completed = subprocess.run(command, capture_output=True, text=True, check=False)
        evidence = collect_candidate_evidence(candidate_project, workspace, completed.returncode)
        results.append(
            {
                "id": candidate["id"],
                "workspace": str(workspace),
                "parameters": candidate["parameters"],
                "exit_code": completed.returncode,
                **evidence,
            }
        )
    payload = {"schema_version": SCHEMA_VERSION, "results": results}
    dump_json(sweep_result(project, name), payload)
    return payload
