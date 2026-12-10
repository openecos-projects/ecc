"""Terminal and JSON views of workspace diagnostic reports."""

import json
from collections import Counter

import typer


def display(report: dict, *, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return
    records = report["diagnostics"]
    root = report.get("root_cause") or next((d for d in records if d["severity"] == "blocker"), {})
    status = report.get("status") or ("ready" if report.get("ready") else "blocked")
    typer.echo(f"Status / Root Cause\n  {status}  {root.get('summary', '')}".rstrip())
    typer.echo("\nEvidence")
    checks = report.get("checks") or report.get("preflight", {}).get("checks", [])
    if checks:
        counts = Counter(item["status"] for item in checks)
        typer.echo(
            "  Checks  " + ", ".join(f"{count} {status}" for status, count in counts.items())
        )
        for item in checks:
            if item["status"] == "unverified":
                typer.echo(f"  {item['id']}  {item['summary']}")
    for record in records:
        typer.echo(f"  [{record['severity']}] {record['code']}  {record['summary']}")
    if not records:
        typer.echo("  No findings.")
    if "checklist" in report:
        typer.echo(f"  Checklist  {report['checklist']['status']}")
    if "qor" in report:
        typer.echo(f"  QoR score {report['qor']['score']}")
    typer.echo("\nImpact / Recovery")
    if plan := report.get("plan"):
        typer.echo("  Planned steps  " + ", ".join(plan["steps"]))
    typer.echo("  Recovery step  " + (root.get("recovery_start_step") or "—"))
    if root.get("blocked_steps"):
        typer.echo("  Blocked steps  " + ", ".join(root["blocked_steps"]))
    actions = [
        a.get("cli_command") or a["label_fallback"] for d in records for a in d.get("actions", [])
    ]
    typer.echo("\nNext Actions")
    for action in dict.fromkeys(report.get("next_actions", []) + actions or ["None."]):
        typer.echo(f"  {action}")
