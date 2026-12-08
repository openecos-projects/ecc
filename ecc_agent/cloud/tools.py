"""Map the common tools to ECC Cloud HTTP endpoints."""

import re
from pathlib import PurePosixPath
from urllib.parse import quote

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard, PolicyTier, is_candidate_record
from ecc_agent.tools.diagnostics import attach_sta_attribution, log_mode, step_events
from ecc_agent.tools.source_text import (
    RTL_SUFFIXES,
    patch_input,
    prepare_patch,
    source_path,
    text_slice,
)
from ecc_agent.tools.sweep import comparison_ids, sweep_targets

from . import geometry, waveform
from .client import CloudClient, CloudHTTPError
from .jobs import latest_job_id


def _pick(args: Arguments, *keys: str) -> Arguments:
    return {key: args[key] for key in keys if key in args}


def _segment(value: str) -> str:
    if value in {".", ".."}:
        raise ToolError("Invalid API identifier")
    return quote(value, safe="")


def _project(args: Arguments) -> str:
    if "projectId" not in args:
        raise ToolError("projectId is required in cloud mode")
    return "/api/projects/" + _segment(args["projectId"])


def _workspace(args: Arguments, key: str = "workspaceId") -> str:
    return f"{_project(args)}/workspaces/{PathGuard.workspace_id(args[key])}"


def _compact_design(design: object) -> object:
    if not isinstance(design, dict) or not isinstance(io_pins := design.get("io_pins"), dict):
        return design
    pin_list = io_pins.get("list")
    if not isinstance(pin_list, list) or len(pin_list) <= 10:
        return design
    sample_size = 8
    return {
        **design,
        "io_pins": {
            "number": io_pins.get("number", len(pin_list)),
            "sample": [
                name
                for pin in pin_list[:sample_size]
                if isinstance(pin, dict) and (name := pin.get("name"))
            ],
            "omitted": len(pin_list) - sample_size,
        },
    }


def _compact_runtime(runtime: object) -> object:
    if not isinstance(runtime, dict) or not isinstance(mpcs := runtime.get("mpcs"), list):
        return runtime
    compact_mpcs = []
    for mpc in mpcs:
        if (
            isinstance(mpc, dict)
            and isinstance(spec := mpc.get("spec"), dict)
            and isinstance(designs := spec.get("designs"), list)
        ):
            mpc = {**mpc, "spec": {**spec, "designs": [_compact_design(d) for d in designs]}}
        compact_mpcs.append(mpc)
    return {**runtime, "mpcs": compact_mpcs}


class CloudTools:
    def __init__(self, client: CloudClient, policy: PolicyTier):
        self.client = client
        self.policy = policy

    def capabilities(self, _args: Arguments) -> object:
        return {
            "user": self.client.request("GET", "/api/auth/me"),
            "runtime": _compact_runtime(self.client.request("GET", "/api/system/runtime")),
        }

    def list_projects(self, _args: Arguments) -> object:
        return self.client.request("GET", "/api/projects")

    def project_info(self, args: Arguments) -> object:
        return self.client.request("GET", _project(args))

    def project_configure(self, args: Arguments) -> object:
        path = _project(args)
        if args["action"] == "configure":
            body = {k: v for k, v in args.items() if k not in {"action", "projectId"}}
            return self.client.request("POST", path + "/configure", body=body)
        body = _pick(args, "topModule")
        if "rtlFiles" in args:
            body["rtlPaths"] = args["rtlFiles"]
        discovery = self.client.request("POST", path + "/hdl/discover", body=body)
        project = self.client.request("GET", path)
        return {
            **discovery,
            "currentConfig": project.get(
                "currentConfig", project.get("manifest", {}).get("base_design", {})
            ),
            "workspaces": [row["workspace_id"] for row in project.get("workspaces", [])],
        }

    def workspace_status(self, args: Arguments) -> object:
        return self.client.request("GET", _workspace(args) + "/overview")

    def diagnose(self, args: Arguments) -> object:
        query = _pick(args, "includeMpc", "maxFindings", "maxCriticalPaths", "maxDrcHotspots")
        if "includeMpc" in query:
            query["includeMpc"] = str(query["includeMpc"]).lower()
        result = self.client.request("GET", _workspace(args) + "/diagnostics", query=query)
        if isinstance(result, dict):
            attach_sta_attribution(result, limit=args.get("maxCriticalPaths", 5))
        return result

    def read_report(self, args: Arguments) -> object:
        report = args.get("report", "step" if "stepId" in args else "overview")
        if report == "step":
            if "stepId" not in args:
                raise ToolError("stepId is required for a step report")
            endpoint = "/steps/" + _segment(args["stepId"])
        else:
            endpoint = "/signoff/inspect" if report == "signoff" else "/overview"
        return self.client.request("GET", _workspace(args) + endpoint)

    def read_log(self, args: Arguments) -> object:
        base = _workspace(args)
        if mode := log_mode(args):
            return self._log_evidence(base, mode, args)
        if "query" in args:
            return self.client.request("GET", base + "/logs/search", query={"q": args["query"]})
        if "stepId" not in args:
            raise ToolError("Provide stepId or query")
        return self.client.request(
            "GET",
            base + "/steps/" + _segment(args["stepId"]) + "/log",
            query={"offset": args.get("offset", 0), "maxBytes": args.get("maxBytes", 16384)},
        )

    def _log_evidence(self, base: str, mode: str, args: Arguments) -> object:
        diagnostics = self.client.request("GET", base + "/diagnostics")
        steps = diagnostics.get("flow", {}).get("steps", [])
        events = step_events(steps, args)
        if mode == "events":
            return events
        step = args["stepId"]
        options = _pick(args, "offset", "maxBytes")
        options.setdefault("maxBytes", 16384)
        log = self.client.request("GET", base + "/steps/" + _segment(step) + "/log", query=options)
        excerpt = (log or {}).get("content", "")
        failures = [event for event in events if event["level"] == "error"]
        lines = [
            {"step": step, "level": "error", "text": line[:400]}
            for line in excerpt.splitlines()
            if re.search(r"\b(error|failed|failure|fatal|crash|panic)\b", line, re.IGNORECASE)
        ]
        return (failures + lines[-30:])[:30]

    def param_list(self, args: Arguments) -> object:
        return self._params(args, "params")

    def param_diff(self, args: Arguments) -> object:
        return self._params(args, "diff")

    def _params(self, args: Arguments, field: str) -> object:
        if "workspaceId" not in args:
            return self.client.request("GET", "/api/system/param-catalog")
        query = {**_pick(args, "step"), "all": str(args.get("all", False)).lower()}
        result = self.client.request("GET", _workspace(args) + "/params", query=query)
        return result[field] if isinstance(result, dict) and field in result else result

    def mpc_validate(self, args: Arguments) -> object:
        if "rtl" in args:
            raise ToolError("Cloud validates the RTL already attached to the project")
        return self.client.request("POST", _project(args) + "/mpc/validate", body={})

    def compare_workspaces(self, args: Arguments) -> object:
        other = PathGuard.workspace_id(args["otherWorkspaceId"])
        return self.client.request("GET", _workspace(args) + "/compare", query={"other": other})

    def candidate_create(self, args: Arguments) -> object:
        body = _pick(args, "candidateId", "from", "to", "sets", "skipDisplayPlots", "label")
        if "candidateId" in body:
            candidate = PathGuard.workspace_id(body["candidateId"])
            if self.policy == PolicyTier.CANDIDATE and not is_candidate_record(candidate, {}):
                raise ToolError("Use a cand_ or ecc_cand_ prefix for a new candidate")
        body.setdefault("skipDisplayPlots", True)
        return self.client.request("POST", _workspace(args) + "/candidates", body=body)

    def sweep_create(self, args: Arguments) -> object:
        sweep_targets(args, self.policy)
        body = {
            **_pick(args, "prefix", "variants", "from", "to"),
            "aiCandidate": True,
            "skipDisplayPlots": args.get("skipDisplayPlots", True),
            "runImmediately": args.get("runImmediately", False),
        }
        return self.client.request("POST", _workspace(args) + "/sweep", body=body)

    def sweep_compare(self, args: Arguments) -> object:
        query = {"candidates": ",".join(comparison_ids(args))}
        if objectives := args.get("objectives"):
            query["objectives"] = ",".join(objectives)
        return self.client.request("GET", _workspace(args) + "/sweep-compare", query=query)

    def candidate_run(self, args: Arguments) -> object:
        path = _workspace(args, "candidateId")
        candidate = args["candidateId"]
        project = self.client.request("GET", _project(args))
        record = next(
            (row for row in project.get("workspaces", []) if row.get("workspace_id") == candidate),
            None,
        )
        baseline = (project.get("manifest", {}).get("qor_baseline") or {}).get("workspace_id")
        if record is None or candidate == baseline or not is_candidate_record(candidate, record):
            raise ToolError("The workspace is not a candidate")
        if record.get("status") == "archived":
            raise ToolError("The candidate is archived")
        body = _pick(args, "from", "to", "only", "resume", "force")
        if not body:
            body["resume"] = True
        return self.client.request("POST", path + "/runs", body=body)

    def job_status(self, args: Arguments) -> object:
        job_id = args.get("jobId") or latest_job_id(self.client, args)
        path = "/api/jobs/" + _segment(job_id)
        job = self.client.request("GET", path)
        if args.get("tail"):
            logs = self.client.request(
                "GET",
                path + "/logs",
                query={"tail": "true", "maxBytes": args.get("maxBytes", 16384)},
            )
            return {"job": job, "logs": logs}
        return job

    def candidate_adopt(self, args: Arguments) -> object:
        candidate = PathGuard.workspace_id(args["candidateId"])
        body = _pick(args, "keys", "includeDisplayParams", "dryRun", "expectedRevision", "reason")
        return self.client.request(
            "POST",
            f"{_workspace(args)}/candidates/{candidate}/adopt",
            body=body,
        )

    def param_apply(self, args: Arguments) -> object:
        body = _pick(args, "step", "expectedRevision")
        body.update(sets=args.get("sets", []), unsets=args.get("unsets", []))
        return self.client.request("PATCH", _workspace(args) + "/params", body=body)

    def macro_manage(self, args: Arguments) -> object:
        path = _workspace(args) + "/macros"
        action = args["action"]
        if action == "show":
            return self.client.request("GET", path)
        body = _pick(args, "expectedRevision", "commitStepOutput")
        if action == "import":
            if "content" not in args or "path" in args:
                raise ToolError("Cloud macro import requires Tcl content")
            body["placements"] = _macro_placements(args["content"])
        else:
            fields = ("instance", "x", "y", "orientation") if action == "set" else ("instance",)
            if any(key not in args for key in fields):
                raise ToolError(f"Macro {action} requires {', '.join(fields)}")
            current = self.client.request("GET", path)
            existing = current.get("placements")
            if existing is None:
                existing = _macro_placements(current["macroLocationTcl"])
            placements = [
                _pick(row, "instance", "x", "y", "orientation")
                for row in existing
                if row["instance"] != args["instance"]
            ]
            if action == "set":
                placements.append(_pick(args, *fields))
            body["placements"] = placements
            revision = current.get("workspaceRevision", current.get("revision"))
            if revision is not None:
                body.setdefault("expectedRevision", revision)
        return self.client.request("PUT", path, body=body)

    def file_list(self, args: Arguments) -> object:
        base = _project(args) + "/files"
        prefix = args.get("prefix", "")
        limit = min(args.get("maxResults", 100), 1000)
        if "query" in args:
            response = self.client.request("GET", base + "/search", query={"q": args["query"]})
            matches = [
                _pick(row, "path", "line", "text")
                for row in response["matches"]
                if row["path"].startswith(prefix)
            ]
            return {
                "matches": matches[:limit],
                "truncated": response.get("truncated", False) or len(matches) > limit,
            }
        response = self.client.request("GET", base)
        files = [path for path in response["files"] if path.startswith(prefix)]
        return {"files": files[:limit], "truncated": len(files) > limit}

    def file_read(self, args: Arguments) -> object:
        path = source_path(args["path"])
        data = self.client.request("GET", _project(args) + "/files/content", query={"path": path})
        return text_slice(path, data["content"], args)

    def file_patch(self, args: Arguments) -> object:
        path, full = patch_input(args)
        endpoint = _project(args) + "/files/content"
        try:
            current = self.client.request(
                "GET", endpoint, query={"path": path}, require_unredacted=True
            )["content"]
        except CloudHTTPError as exc:
            if not full or exc.status != 404:
                raise
            current = ""
        content, result = prepare_patch(path, args, current)
        body = {"path": path, "content": content, **_pick(args, "baseSha256", "dryRun")}
        self.client.request("PUT", endpoint, body=body)
        return result

    def fastcheck(self, args: Arguments) -> object:
        return self.client.request(
            "POST",
            _project(args) + "/fastcheck",
            body=_pick(args, "rtlFiles", "topModule", "engines", "overrides"),
        )

    def sim_run(self, args: Arguments) -> object:
        base = _project(args) + "/simulations"
        action = args.get("action", "run")
        if action == "list":
            return self.client.request("GET", base)
        if action == "detail":
            if not args.get("simId"):
                raise ToolError("simId is required for simulation detail")
            return self.client.request("GET", base + "/" + _segment(args["simId"]))
        body = _pick(args, "rtlFiles", "testbench", "topModule", "timeoutSec")
        if "rtlFiles" not in body:
            data = self.client.request("GET", _project(args) + "/files")
            body["rtlFiles"] = [
                path
                for path in data["files"]
                if path.startswith("rtl/")
                and PurePosixPath(path).suffix.lower() in RTL_SUFFIXES
                and path != body.get("testbench")
            ]
        return self.client.request("POST", base, body=body)

    def waveform_inspect(self, args: Arguments) -> object:
        if "vcdPath" in args:
            raise ToolError("Cloud waveform inspection uses a simulation ID")
        base = _project(args) + "/simulations"
        sim_id = args.get("simId")
        if sim_id is None:
            runs = self.client.request("GET", base)["runs"]
            sim_id = next(
                (row.get("id") or row["simId"] for row in runs if row.get("hasWaveform")), None
            )
            if sim_id is None:
                raise ToolError("No saved simulation waveform")
        return waveform.waveform_inspect(
            self.client,
            base + "/" + _segment(sim_id) + "/waveform",
            sim_id,
            args,
        )

    def geometry_probe(self, args: Arguments) -> object:
        if not args.get("workspaceId"):
            raise ToolError("workspaceId is required for cloud geometry")
        return geometry.geometry_probe(self.client, _workspace(args) + "/layout", args)


def _macro_placements(content: str) -> list[Arguments]:
    placements = []
    for line in content.splitlines():
        tokens = line.split()
        if not tokens or tokens[0].startswith("#") or tokens[0] == "setInstancePlacementStatus":
            continue
        if len(tokens) != 5 or tokens[0] != "placeInstance":
            raise ToolError("Expected a placeInstance Tcl command")
        _, instance, x, y, orientation = tokens
        placements.append(
            {"instance": instance, "x": float(x), "y": float(y), "orientation": orientation}
        )
    return placements
