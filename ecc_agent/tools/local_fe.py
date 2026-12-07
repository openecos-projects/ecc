"""Adapt the optional ECC-FE CLI to the local MCP tool contract."""

import re
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard, read_object

from .local_project import LocalProject
from .runner import EccSubprocessRunner

_STEP_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*")
_UNKNOWN_COMMAND = re.compile(
    r"\b(?:no such command|unknown (?:sub)?command|invalid choice)\b", re.I
)
_FINDING_LIMIT = 20


def call_fe(
    project: LocalProject, runner: EccSubprocessRunner, binary: str, args: Arguments
) -> object:
    action = args.get("action", "check")
    guard = PathGuard(project.path)
    selector = project.cli_args()
    if "workspaceDir" in args:
        relative = Path(args["workspaceDir"])
        if relative.is_absolute():
            raise ToolError("workspaceDir must be project-relative")
        workspace = guard.resolve_unlinked(relative)
        selector = ["--workspace", str(workspace)]
        guard = PathGuard(workspace)

    options = []
    for name in ("step", "from", "to", "only"):
        if name not in args:
            continue
        if action != "run" and (name != "step" or action != "status"):
            raise ToolError(f"{name} is unavailable for ECC-FE action {action}")
        if not _STEP_NAME.fullmatch(args[name]):
            raise ToolError(f"Invalid ECC-FE {name} step name")
        if action == "run":
            options.extend((f"--{name}", args[name]))

    is_qor = action in ("qor", "coverage")
    command = ("report", "qor") if is_qor else (action,)
    try:
        if action == "handoff":
            # The CLI produces files even in JSON mode. Keep those writes outside the project.
            with TemporaryDirectory(prefix="ecc-fe-handoff-") as directory:
                result = runner.run(
                    *command, *selector, "--output", directory, "--json", command=(binary,)
                )
                return _handoff(result, Path(directory))
        accepted = (0, 1) if is_qor else (0,)
        result = runner.run(
            *command, *selector, *options, "--json", command=(binary,), accepted=accepted
        )
    except ToolError as exc:
        if str(exc).startswith("ECC command exited") and _UNKNOWN_COMMAND.search(str(exc)):
            raise ToolError(f"Installed ecc-fe does not support {' '.join(command)}") from None
        raise

    if action == "status" and "step" in args:
        steps = [row for row in _records(result) if row.get("step") == args["step"]]
        if not steps:
            raise ToolError(f"Unknown ECC-FE step: {args['step']}")
        return {**result, "records": steps} if isinstance(result, dict) else steps
    if is_qor:
        report = _report_record(result, "frontend_qor")
        metrics = _simulation_metrics(report)
        summary = _coverage(report, guard, metrics)
        if action == "coverage":
            return summary
        return {
            **summary,
            "status": report.get("status"),
            "steps": report.get("steps", {}),
            "summaries": report.get("summaries", {}),
            "toggleCoverage": metrics.get("toggle_coverage"),
        }
    return result


def _object(value: object) -> Arguments:
    return value if isinstance(value, dict) else {}


def _records(value: object) -> list[Arguments]:
    if isinstance(value, dict):
        value = value.get("records", [value])
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _report_record(result: object, kind: str) -> Arguments:
    records = _records(result)
    for row in records:
        if row.get("kind") == kind:
            return row
    error = next((row for row in records if row.get("kind") == "error"), {})
    raise ToolError(f"ECC-FE did not return {kind}: {error.get('error', 'missing record')}")


def _simulation_metrics(report: Arguments) -> Arguments:
    sim = _object(_object(report.get("qor")).get("sim"))
    metrics = _object(sim.get("metrics"))
    return {
        row["id"]: row.get("value")
        for row in _records(metrics.get("metrics"))
        if isinstance(row.get("id"), str)
    }


def _coverage(report: Arguments, guard: PathGuard, metrics: Arguments) -> Arguments:
    sim = _object(_object(report.get("qor")).get("sim"))
    score = _object(_object(sim.get("summary")).get("score"))
    coverage_score = metrics.get("coverage_score")
    for component in _records(score.get("components")):
        if component.get("id") == "code_coverage" and component.get("evaluated") is True:
            earned, possible = component.get("earned"), component.get("possible")
            if (
                isinstance(earned, (float, int))
                and isinstance(possible, (float, int))
                and possible > 0
            ):
                coverage_score = round(100 * earned / possible, 3)
            break

    passed = metrics.get("passed_case_count")
    failed = metrics.get("failed_case_count")
    cases = None
    if type(passed) is int and type(failed) is int:
        cases = {"passed": passed, "failed": failed, "total": passed + failed}
    return {
        "coverageScore": coverage_score,
        "lineCoverage": metrics.get("line_coverage"),
        "branchCoverage": metrics.get("branch_coverage"),
        "simCases": cases,
        "reviewFindings": _review_findings(report, guard),
    }


def _review_findings(report: Arguments, guard: PathGuard) -> list[Arguments]:
    detail = _object(report.get("detail_paths")).get("review")
    review = _object(_object(report.get("qor")).get("review"))
    hotspots = _records(_object(review.get("hotspots")).get("hotspots"))
    findings = []
    if isinstance(detail, str):
        # QoR hotspots omit source line numbers. Read the sibling review report for locations.
        with suppress(OSError, ValueError):
            path = guard.resolve_unlinked(Path(detail).with_name("rtl_review.json"))
            issues = _records(read_object(path).get("issues"))
            findings = [row for row in issues if row.get("waived") is not True]
    return [
        {
            "file": str(
                row.get("file") or _object(row.get("source")).get("path") or row.get("source") or ""
            )[:512],
            "line": row.get("line"),
            "severity": str(row.get("severity", ""))[:32],
            "message": str(row.get("detail") or row.get("description") or row.get("title") or "")[
                :512
            ],
        }
        for row in (findings or hotspots)[:_FINDING_LIMIT]
    ]


def _handoff(result: object, directory: Path) -> Arguments:
    row = _report_record(result, "handoff")
    source = row.get("clock_port_source")
    if source == "parameter":
        source = "declared"
    elif source == "detected":
        source = "inferred"
    filelist = row.get("filelist")
    if isinstance(filelist, str) and Path(filelist).is_relative_to(directory):
        # Return the generated list itself because the temporary file is removed.
        filelist = PathGuard(directory).resolve_unlinked(filelist).read_text(encoding="utf-8")
    return {
        "top": row.get("top"),
        "clock_port": row.get("clock_port"),
        "clock_port_source": source,
        "filelist": filelist,
        "constraints": row.get("constraints", {"sdc": row.get("sdc")}),
    }
