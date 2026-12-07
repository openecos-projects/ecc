"""The tool contract shared by local and cloud adapters."""

from dataclasses import dataclass
from typing import Any

from ecc_agent.policy import PolicyTier

_STRING = {"type": "string", "minLength": 1}
_TEXT = {"type": "string"}
_BOOL = {"type": "boolean"}
_COUNT = {"type": "integer", "minimum": 1}
_OFFSET = {"type": "integer", "minimum": 0}
_STRINGS = {"type": "array", "items": _STRING}
_PROJECT = {"projectId": _STRING}
_WORKSPACE = {**_PROJECT, "workspaceId": _STRING}
_RANGE = {"from": _STRING, "to": _STRING}
_RUN = {**_RANGE, "only": _STRING, "resume": _BOOL, "force": _BOOL}
_REPORT = {"enum": ["overview", "step", "signoff"]}
_ACTION = {"enum": ["show", "set", "remove", "import"]}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    required_policy: PolicyTier = PolicyTier.READ_ONLY

    def policy_for(self, args: dict[str, Any]) -> PolicyTier:
        if self.name == "ecc_macro_manage" and args["action"] != "show":
            return PolicyTier.WORKSPACE_WRITE
        return self.required_policy

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def tool(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    *,
    required: tuple[str, ...] = (),
    policy: PolicyTier = PolicyTier.READ_ONLY,
) -> ToolSpec:
    return ToolSpec(
        "ecc_" + name,
        description,
        {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
        policy,
    )


CANONICAL_TOOLS = (
    tool("capabilities", "Discover ECC runtime capabilities."),
    tool("list_projects", "List available projects."),
    tool("project_info", "Read project metadata and workspace declarations.", _PROJECT),
    tool("workspace_status", "Read workspace flow status.", _WORKSPACE, required=("workspaceId",)),
    tool(
        "diagnose",
        "Summarize workspace failures, QoR, and next actions.",
        {
            **_WORKSPACE,
            "includeMpc": _BOOL,
            "maxFindings": _COUNT,
            "maxCriticalPaths": _COUNT,
            "maxDrcHotspots": _COUNT,
        },
        required=("workspaceId",),
    ),
    tool(
        "read_report",
        "Read a workspace overview, a step report, or signoff readiness.",
        {**_WORKSPACE, "stepId": _STRING, "report": _REPORT},
        required=("workspaceId",),
    ),
    tool(
        "read_log",
        "Read a step log or search workspace logs.",
        {**_WORKSPACE, "stepId": _STRING, "query": _STRING, "offset": _OFFSET, "maxBytes": _COUNT},
        required=("workspaceId",),
    ),
    tool(
        "param_list",
        "List effective workspace parameters or the global catalog.",
        {**_WORKSPACE, "step": _STRING, "all": _BOOL},
    ),
    tool(
        "param_diff",
        "Read workspace overrides and their baseline values.",
        {**_WORKSPACE, "step": _STRING, "all": _BOOL},
    ),
    tool(
        "mpc_validate",
        "Validate the project's MPC metadata and mpc66-v1 RTL interface.",
        {**_PROJECT, "rtl": _STRING},
    ),
    tool(
        "compare_workspaces",
        "Compare committed evidence for two workspaces.",
        {**_WORKSPACE, "otherWorkspaceId": _STRING},
        required=("workspaceId", "otherWorkspaceId"),
    ),
    tool(
        "candidate_create",
        "Fork a baseline into a candidate with optional parameter overrides.",
        {
            **_WORKSPACE,
            **_RANGE,
            "candidateId": _STRING,
            "sets": _STRINGS,
            "skipDisplayPlots": _BOOL,
            "label": _STRING,
        },
        required=("workspaceId",),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "candidate_run",
        "Run or resume an existing candidate workspace.",
        {**_PROJECT, **_RUN, "candidateId": _STRING},
        required=("candidateId",),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "job_status",
        "Read a cloud job or local candidate workspace status.",
        {**_WORKSPACE, "jobId": _STRING, "tail": _BOOL, "maxBytes": _COUNT},
    ),
    tool(
        "candidate_adopt",
        "Apply selected candidate overrides to its source workspace.",
        {
            **_WORKSPACE,
            "candidateId": _STRING,
            "keys": _STRINGS,
            "includeDisplayParams": _BOOL,
            "dryRun": _BOOL,
            "expectedRevision": _COUNT,
            "reason": _TEXT,
        },
        required=("workspaceId", "candidateId"),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "param_apply",
        "Apply a batch of workspace parameter changes.",
        {
            **_WORKSPACE,
            "sets": _STRINGS,
            "unsets": _STRINGS,
            "step": _STRING,
            "expectedRevision": _COUNT,
        },
        required=("workspaceId",),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "macro_manage",
        "Show, set, remove, or import workspace macro placements.",
        {
            **_WORKSPACE,
            "action": _ACTION,
            "instance": _STRING,
            "x": {"type": "number"},
            "y": {"type": "number"},
            "orientation": _STRING,
            "path": _STRING,
            "content": _TEXT,
            "expectedRevision": _COUNT,
            "commitStepOutput": _BOOL,
        },
        required=("workspaceId", "action"),
    ),
)

FE_CHECK = tool("fe_check", "Validate RTL inputs with ECC-FE.", _PROJECT)
GEOM_PROBE = tool(
    "geom_probe",
    "Inspect a saved geometry manifest.",
    {"path": _STRING},
    required=("path",),
)
