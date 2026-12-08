"""Resolve workspace jobs from the owner-wide job list."""

from ecc_agent.mcp.registry import Arguments, ToolError

from .client import CloudClient


def latest_job_id(client: CloudClient, args: Arguments) -> str:
    if not args.get("projectId") or not args.get("workspaceId"):
        raise ToolError("Provide jobId or both projectId and workspaceId")
    scope = {key: args[key] for key in ("projectId", "workspaceId")}
    jobs = client.request("GET", "/api/jobs", query=scope)
    matching = [job for job in jobs if all(job.get(key) == value for key, value in scope.items())]
    if not matching:
        raise ToolError("No jobs found for this project and workspace")

    def priority(job: Arguments) -> tuple[bool, str]:
        active = job["status"] in ("queued", "running", "cancelling")
        return active, (None if active else job.get("finishedAt")) or job["queuedAt"]

    return max(matching, key=priority)["id"]
