"""The tool contract shared by local and cloud adapters."""

from ecc_agent.policy import PolicyTier
from ecc_agent.tools.tuning.contract import TUNE_SESSION

from .contract import (
    CONFIGURE_INPUTS,
    FASTCHECK_INPUTS,
    OFFSET,
    SETS,
    STRING,
    STRINGS,
    SWEEP_VARIANT,
    TEXT,
    coordinates,
    count,
    field,
    flag,
    string,
)
from .contract import ToolSpec as ToolSpec
from .contract import tool as tool

_PROJECT = {
    "projectId": string(
        'Optional project selector. Omit (or pass ".") for the active local project; '
        "in cloud mode pass a project ID from ecc_list_projects."
    ),
}
_WORKSPACE = {
    **_PROJECT,
    "workspaceId": string('Exact workspace ID (e.g., "baseline" or an ID from ecc_project_info).'),
}
_RANGE = {
    "from": string("First flow step in the selected range."),
    "to": string("Last flow step in the selected range."),
}
_ONLY = string("Run a single named step.")
_RUN = {
    **_RANGE,
    "only": _ONLY,
    "resume": flag("Resume from existing step results."),
    "force": flag("Force the requested steps to rerun."),
}
_REPORT = {"enum": ["overview", "step", "signoff"]}
_ACTION = {"enum": ["show", "set", "remove", "import"]}
_STEP = string("Step ID from ecc_workspace_status.")
_SKIP_PLOTS = flag("Set true to skip display plots on exploratory candidates (default true).")
_CANDIDATE = string("Exact candidate ID returned by candidate or sweep creation.")
_REVISION = count("Require the destination workspace to match this revision.")
_BYTES = count("Maximum bytes of text to return.")
_PATH = string("Project-relative source path from ecc_file_list.")
_RTL_FILES = (
    "rtlFiles lists design RTL sources only (do not include testbench); "
    "omit rtlFiles to auto-discover under rtl/."
)
_PARAMS = {
    **_WORKSPACE,
    "step": string("Filter parameters by flow step."),
    "all": flag("Include defaults when listing parameters."),
}
DEFAULT_SWEEP_OBJECTIVES = ("wns", "tns", "area", "drc")

CANONICAL_TOOLS = (
    tool("capabilities", "Discover runtime capabilities before choosing tools for this session."),
    tool("list_projects", "List accessible projects to obtain an exact cloud project ID."),
    tool(
        "project_info",
        "Read design metadata and discover exact workspace IDs for subsequent calls.",
        _PROJECT,
    ),
    tool(
        "workspace_status",
        "Read workspace flow status to identify failed or pending steps.",
        _WORKSPACE,
        required=("workspaceId",),
    ),
    tool(
        "diagnose",
        "Triage failures and QoR with bounded findings, critical paths, and DRC hotspots.",
        {
            **_WORKSPACE,
            "includeMpc": flag("Include MPC validation in the diagnosis."),
            "maxFindings": count("Cap returned findings, e.g. 5 for triage."),
            "maxCriticalPaths": count("Cap reported critical paths, e.g. 3 for timing triage."),
            "maxDrcHotspots": count("Cap reported DRC hotspots, e.g. 5 for signoff triage."),
        },
        required=("workspaceId",),
    ),
    tool(
        "read_report",
        "Inspect overview or signoff readiness, or request a single step by stepId.",
        {
            **_WORKSPACE,
            "stepId": _STEP,
            "report": field(_REPORT, "Use step with stepId, signoff for readiness, or overview."),
        },
        required=("workspaceId",),
    ),
    tool(
        "read_log",
        "Read a step log, search workspace logs, or isolate structured failures and events.",
        {
            **_WORKSPACE,
            "stepId": _STEP,
            "query": string("Text to search for across workspace logs."),
            "offset": field(OFFSET, "Starting byte offset in the log."),
            "maxBytes": _BYTES,
            "errorsOnly": flag("Return failure evidence for stepId. Use separately from events."),
            "events": flag("Return structured events, optionally filtered by level or stepId."),
            "level": field(
                {"enum": ["warning", "error", "info"]}, "Minimum severity when events=true."
            ),
        },
        required=("workspaceId",),
    ),
    tool("param_list", "Look up supported parameter keys before setting overrides.", _PARAMS),
    tool("param_diff", "Inspect overrides and baseline values before selecting keys.", _PARAMS),
    tool(
        "mpc_validate",
        "Validate MPC metadata and the five-port mpc66-v1 RTL contract. Start locally with {}.",
        {
            **_PROJECT,
            "rtl": string("Local project-relative RTL source containing the top module."),
        },
    ),
    tool(
        "compare_workspaces",
        "Compare committed evidence for workspaceId (baseline) and otherWorkspaceId (candidate).",
        {
            **_WORKSPACE,
            "otherWorkspaceId": string(
                "Exact ID of the comparison workspace, usually the candidate."
            ),
        },
        required=("workspaceId", "otherWorkspaceId"),
    ),
    tool(
        "candidate_create",
        "Fork workspaceId with overrides. Use the returned candidate ID to run and compare.",
        {
            **_WORKSPACE,
            **_RANGE,
            "candidateId": string("Omit to generate an ID, or start with cand_ or ecc_cand_."),
            "sets": SETS,
            "skipDisplayPlots": _SKIP_PLOTS,
            "label": string("Display label for the new candidate."),
        },
        required=("workspaceId",),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "sweep_create",
        "Fork variants from the exact source workspaceId using prefix for candidate IDs. "
        "Set skipDisplayPlots=true for speed and runImmediately=false to create without running.",
        {
            **_WORKSPACE,
            **_RANGE,
            "prefix": string("Start with cand_ or ecc_cand_, e.g. cand_setup."),
            "variants": {
                "type": "array",
                "items": SWEEP_VARIANT,
                "minItems": 2,
                "maxItems": 6,
                "description": "2-6 variants with sets, optional unique suffix, and label.",
            },
            "skipDisplayPlots": _SKIP_PLOTS,
            "runImmediately": flag("Set false to create without running (default)."),
        },
        required=("workspaceId", "prefix", "variants"),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "sweep_compare",
        "Rank candidates against the baseline. Review the Pareto frontier before adoption.",
        {
            **_WORKSPACE,
            "candidateIds": {
                **STRINGS,
                "minItems": 1,
                "maxItems": 12,
                "description": "Exact IDs of candidates to compare against workspaceId.",
            },
            "objectives": {
                "type": "array",
                "items": {"enum": [*DEFAULT_SWEEP_OBJECTIVES, "wirelength"]},
                "description": "Metrics used to compute Pareto dominance.",
            },
        },
        required=("workspaceId", "candidateIds"),
    ),
    tool(
        "candidate_run",
        "Run an existing candidate. Poll the returned cloud jobId with ecc_job_status.",
        {**_PROJECT, **_RUN, "candidateId": _CANDIDATE},
        required=("candidateId",),
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "job_status",
        "Poll a cloud run by jobId or inspect a local candidate by workspaceId.",
        {
            **_WORKSPACE,
            "jobId": string(
                "Omit for the latest active or most recently completed cloud job for workspaceId."
            ),
            "tail": flag("Include a bounded cloud job log tail."),
            "maxBytes": _BYTES,
        },
    ),
    tool(
        "candidate_adopt",
        "dryRun=true previews the exact parameter patch without mutating baseline. "
        "Apply selected overrides after human confirmation.",
        {
            **_WORKSPACE,
            "candidateId": _CANDIDATE,
            "keys": field(STRINGS, "Only adopt these exact parameter keys from the reviewed diff."),
            "includeDisplayParams": flag(
                "Include display-only overrides in the patch (default false)."
            ),
            "dryRun": flag(
                "Set true to preview the exact parameter patch without mutating baseline."
            ),
            "expectedRevision": _REVISION,
            "reason": field(TEXT, "Reason for adopting the reviewed changes."),
        },
        required=("workspaceId", "candidateId"),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "param_apply",
        "Set or unset workspace parameter overrides in one batch, optionally guarded by revision.",
        {
            **_WORKSPACE,
            "sets": SETS,
            "unsets": field(STRINGS, "Parameter keys whose workspace overrides should be removed."),
            "step": string("Scope the parameter changes to this step."),
            "expectedRevision": _REVISION,
        },
        required=("workspaceId",),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "macro_manage",
        "Use action='show' under read-only policy. Mutations require workspace-write.",
        {
            **_WORKSPACE,
            "action": field(
                _ACTION, "Use show to inspect, set or remove one instance, or import placements."
            ),
            "instance": string("Exact macro instance name for set or remove."),
            "x": field({"type": "number"}, "Placement X coordinate for set."),
            "y": field({"type": "number"}, "Placement Y coordinate for set."),
            "orientation": string("Macro orientation for set."),
            "path": string("Local project-relative placement Tcl file for import."),
            "content": field(TEXT, "Placement Tcl for import. Required in cloud mode."),
            "expectedRevision": _REVISION,
            "commitStepOutput": flag("Commit the imported placement as step output."),
        },
        required=("workspaceId", "action"),
    ),
    tool(
        "file_list",
        "Find project-relative paths by prefix or search source text before reading a file.",
        {
            **_PROJECT,
            "prefix": string("Filter by project-relative path prefix, e.g. rtl/."),
            "query": string("Text to search for in project files."),
            "maxResults": count("Maximum number of results to return."),
        },
    ),
    tool(
        "file_read",
        "Read numbered source ranges to locate RTL, testbenches, or exact text for edits.",
        {
            **_PROJECT,
            "path": _PATH,
            "startLine": count("First line to read, starting at 1."),
            "maxLines": count("Maximum number of lines to return."),
            "maxBytes": _BYTES,
        },
        required=("path",),
    ),
    tool(
        "file_patch",
        "Pass oldText and newText for an exact edit, or content for a full file replacement.",
        {
            **_PROJECT,
            "path": _PATH,
            "baseSha256": string(
                "Expected SHA-256 hex digest before editing. Reject stale writes."
            ),
            "dryRun": flag("Preview the unified diff and baseSha256 without writing."),
            "oldText": field(
                TEXT, "Exact non-empty source excerpt to match, including whitespace."
            ),
            "newText": field(TEXT, "Replacement for oldText. Use an empty string to delete it."),
            "replaceAll": flag("Replace every occurrence when oldText has multiple matches."),
            "content": field(
                TEXT, "Complete replacement file text. Omit oldText and newText in this mode."
            ),
        },
        required=("path",),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    tool(
        "sim_run",
        "Run RTL simulation, list saved runs, or inspect a run by simId. " + _RTL_FILES,
        {
            **_PROJECT,
            "action": field(
                {"enum": ["run", "list", "detail"]},
                "Run by default. List and detail are read-only.",
            ),
            "simId": string("Simulation ID from ecc_sim_run."),
            "rtlFiles": field(STRINGS, _RTL_FILES),
            "testbench": string("Project-relative testbench file. Supply it only here."),
            "topModule": string("Simulation root module name, usually the testbench module."),
            "timeoutSec": count("Simulation time budget in seconds."),
        },
        policy=PolicyTier.CANDIDATE,
    ),
    tool(
        "waveform_inspect",
        "Inspect VCD by simId. Bound signals and transitions when tracing X/Z values.",
        {
            **_PROJECT,
            "simId": string("Simulation ID from ecc_sim_run."),
            "vcdPath": string("Local project-relative VCD path as an alternative to simId."),
            "signals": field(STRINGS, "Substrings of hierarchical signal names to inspect."),
            "startTime": field(OFFSET, "First VCD tick in the inspection window."),
            "endTime": field(OFFSET, "Last VCD tick in the inspection window."),
            "maxSignals": count("Cap the number of matching signals returned."),
            "maxTransitions": count("Cap total transitions returned across selected signals."),
            "focusAnomalies": flag("Show signals with X or Z values in the window first."),
        },
    ),
    tool(
        "geometry_probe",
        "Probe saved layout geometry. Begin with a summary for the target workspace.",
        {
            **_WORKSPACE,
            "manifestPath": string(
                "Local manifest path relative to project, or omit and use workspaceId."
            ),
            "query": {
                "enum": ["summary", "search", "maps", "lvs", "timing", "antenna", "point", "net"],
                "description": "Start with summary, then select a focused layout query.",
            },
            "name": string("Layout object name to search for."),
            "netName": string("Net name for a connectivity lookup."),
            "instanceName": string("Instance name to locate."),
            "pinName": string("Pin name to locate."),
            "layer": field(OFFSET, "Numeric layout layer ID."),
            "bbox": coordinates(4, "Integer layout bounds [xmin, ymin, xmax, ymax]."),
            "point": coordinates(2, "Integer layout coordinates [x, y]."),
            "radius": field(OFFSET, "Search radius around point."),
            "nearest": flag("Request the nearest layout object."),
            "mapKind": string("Cloud map kind for a maps query."),
        },
    ),
    tool(
        "fastcheck",
        "Run sub-second slang/verilator syntax and lint checks. Pass candidate RTL as overrides "
        "before applying a diff.",
        {**_PROJECT, **FASTCHECK_INPUTS},
    ),
    tool(
        "project_configure",
        "Discover RTL tops, clocks, resets and MPC66, or configure and run.",
        {**_PROJECT, **CONFIGURE_INPUTS},
        required=("action",),
        policy=PolicyTier.WORKSPACE_WRITE,
    ),
    TUNE_SESSION,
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
        "workspaceDir": STRING,
        "step": STRING,
        **_RANGE,
        "only": _ONLY,
    },
)
GEOM_PROBE = tool(
    "geom_probe",
    "Inspect a saved geometry manifest.",
    {"path": STRING},
    required=("path",),
)
