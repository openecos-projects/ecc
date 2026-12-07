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
_NUMBER = {"type": "number"}
_PROJECT = {"projectId": _STRING}
_WORKSPACE = {**_PROJECT, "workspaceId": _STRING}
_RANGE = {"from": _STRING, "to": _STRING}
_RUN = {**_RANGE, "only": _STRING, "resume": _BOOL, "force": _BOOL}
_REPORT = {"enum": ["overview", "step", "signoff"]}
_ACTION = {"enum": ["show", "set", "remove", "import"]}
DEFAULT_SWEEP_OBJECTIVES = ("wns", "tns", "area", "drc")
_SWEEP_VARIANT = {
    "type": "object",
    "properties": {"suffix": _TEXT, "label": _TEXT, "sets": _STRINGS},
    "required": ["sets"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    required_policy: PolicyTier = PolicyTier.READ_ONLY

    def policy_for(self, args: dict[str, Any]) -> PolicyTier:
        if self.name == "ecc_macro_manage" and args["action"] != "show":
            return PolicyTier.WORKSPACE_WRITE
        if self.name == "ecc_sim_run" and args.get("action") in ("list", "detail"):
            return PolicyTier.READ_ONLY
        if self.name == "ecc_fe_check" and args.get("action") == "run":
            return PolicyTier.CANDIDATE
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
        {
            **_WORKSPACE,
            "stepId": _STRING,
            "query": _STRING,
            "offset": _OFFSET,
            "maxBytes": _COUNT,
            "errorsOnly": _BOOL,
            "events": _BOOL,
            "level": {"enum": ["warning", "error", "info"]},
        },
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
        "sweep_create",
        "Fork two to six candidates with distinct parameter overrides and optionally run them.",
        {
            **_WORKSPACE,
            **_RANGE,
            "prefix": _STRING,
            "variants": {"type": "array", "items": _SWEEP_VARIANT, "minItems": 2, "maxItems": 6},
            "skipDisplayPlots": _BOOL,
            "runImmediately": _BOOL,
        },
        required=("workspaceId", "prefix", "variants"),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "sweep_compare",
        "Compare candidates against a baseline and identify the Pareto frontier.",
        {
            **_WORKSPACE,
            "candidateIds": {**_STRINGS, "minItems": 1, "maxItems": 12},
            "objectives": {
                "type": "array",
                "items": {"enum": [*DEFAULT_SWEEP_OBJECTIVES, "wirelength"]},
            },
        },
        required=("workspaceId", "candidateIds"),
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
    tool(
        "file_list",
        "List project source files or search their text.",
        {**_PROJECT, "prefix": _STRING, "query": _STRING, "maxResults": _COUNT},
    ),
    tool(
        "file_read",
        "Read a bounded line range from a project source file.",
        {**_PROJECT, "path": _STRING, "startLine": _COUNT, "maxLines": _COUNT, "maxBytes": _COUNT},
        required=("path",),
    ),
    tool(
        "file_patch",
        "Replace a project text file or apply an exact text edit.",
        {
            **_PROJECT,
            "path": _STRING,
            "oldText": _TEXT,
            "newText": _TEXT,
            "replaceAll": _BOOL,
            "content": _TEXT,
        },
        required=("path",),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "sim_run",
        "Run RTL simulation, list saved runs, or read run details.",
        {
            **_PROJECT,
            "action": {"enum": ["run", "list", "detail"]},
            "simId": _STRING,
            "rtlFiles": _STRINGS,
            "testbench": _STRING,
            "topModule": _STRING,
            "timeoutSec": _COUNT,
        },
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "waveform_inspect",
        "Inspect VCD transitions and X/Z values in a selected time range.",
        {
            **_PROJECT,
            "simId": _STRING,
            "vcdPath": _STRING,
            "signals": _STRINGS,
            "startTime": _OFFSET,
            "endTime": _OFFSET,
            "maxSignals": _COUNT,
            "maxTransitions": _COUNT,
            "focusAnomalies": _BOOL,
        },
    ),
    tool(
        "geometry_probe",
        "Inspect saved layout geometry and signoff summaries.",
        {
            **_WORKSPACE,
            "manifestPath": _STRING,
            "query": {
                "enum": ["summary", "search", "maps", "lvs", "timing", "antenna", "point", "net"]
            },
            "name": _STRING,
            "netName": _STRING,
            "instanceName": _STRING,
            "pinName": _STRING,
            "layer": _OFFSET,
            "bbox": {"type": "array", "items": _NUMBER, "minItems": 4, "maxItems": 4},
            "point": {"type": "array", "items": _NUMBER, "minItems": 2, "maxItems": 2},
            "radius": _OFFSET,
            "nearest": _BOOL,
            "mapKind": _STRING,
        },
    ),
)

FE_CHECK = tool(
    "fe_check",
    "Check, inspect, or run the local ECC-FE frontend flow.",
    {
        **_PROJECT,
        "action": {
            "enum": ["check", "status", "qor", "coverage", "handoff", "run"],
            "default": "check",
        },
        "workspaceDir": _STRING,
        "step": _STRING,
        **_RANGE,
        "only": _STRING,
    },
)
GEOM_PROBE = tool(
    "geom_probe",
    "Inspect a saved geometry manifest.",
    {"path": _STRING},
    required=("path",),
)
