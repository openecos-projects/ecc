"""Local read-only tools using CLI reports and guarded project files."""

import re
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard

from . import local_fe, local_files, local_geometry, local_sim
from .diagnostics import clock_settings, enrich_diagnosis, log_mode, read_clock_config
from .local_project import LocalProject
from .mpc import validate_mpc
from .runner import EccSubprocessRunner


class LocalRead:
    def __init__(
        self,
        root: Path,
        runner: EccSubprocessRunner,
        optional_tools: dict[str, str | None],
    ):
        self.root = root
        self.runner = runner
        self.optional_tools = optional_tools

    def project(self, args: Arguments) -> LocalProject:
        return LocalProject(self.root, args.get("projectId"))

    def list_projects(self, _args: Arguments) -> list[dict[str, Any]]:
        guard = PathGuard(self.root)
        projects = []
        for path in [self.root, *sorted(self.root.iterdir())]:
            if path.is_symlink() or not path.is_dir():
                continue
            if any(guard.resolve(path / name).is_file() for name in ("project.json", "ecc.toml")):
                project = LocalProject(self.root, str(path))
                projects.append(
                    {
                        "projectId": str(path.relative_to(self.root)),
                        "name": project.manifest.get("name", path.name),
                    }
                )
        return projects

    def project_info(self, args: Arguments) -> object:
        project = self.project(args)
        no_clock, _ = read_clock_config(project.config_path)
        if project.manifest:
            if no_clock is True or clock_settings(project.manifest)[0] is True:
                return {**project.manifest, "noClock": True}
            return project.manifest
        config = self.runner.run("config", *project.cli_args(), "--plain", plain=True)
        return {"config": config, "noClock": True} if no_clock is True else config

    def workspace_status(self, args: Arguments) -> object:
        workspace = args.get("workspaceId") or args.get("jobId")
        if not workspace:
            raise ToolError("workspaceId is required in local mode")
        return self.runner.run("status", *self.project(args).cli_args(workspace), "--json")

    def diagnose(self, args: Arguments) -> object:
        project = self.project(args)
        workspace_id = args["workspaceId"]
        project_args = project.cli_args(workspace_id)
        result = self.runner.run(
            "diagnose",
            "run",
            *project_args,
            "--json",
            accepted=(0, 6),
        )
        enrich_diagnosis(
            result, self.runner, project_args, project.workspace(workspace_id), project.config_path
        )
        if args.get("includeMpc") is True:
            result["mpc"] = self.mpc_validate(args)
        for key, limit in (
            ("findings", "maxFindings"),
            ("staAttribution", "maxCriticalPaths"),
            ("criticalPaths", "maxCriticalPaths"),
            ("drcHotspots", "maxDrcHotspots"),
        ):
            if limit in args and isinstance(result.get(key), list):
                result[key] = result[key][: args[limit]]
        return result

    def read_report(self, args: Arguments) -> object:
        project_args = self.project(args).cli_args(args["workspaceId"])
        report = args.get("report", "step" if "stepId" in args else "overview")
        if report == "signoff":
            return self.runner.run("signoff", "inspect", *project_args, "--json")
        if report == "overview":
            return self.runner.run("report", "step", *project_args, "--json")
        step = args.get("stepId")
        if not step:
            raise ToolError("stepId is required for a step report")
        return self.runner.run("report", "step", *project_args, "--json", "--", step)

    def read_log(self, args: Arguments) -> object:
        project = self.project(args)
        step = args.get("stepId")
        query = args.get("query")
        if step is not None and re.fullmatch(r"[A-Za-z0-9_.@-]+", step) is None:
            raise ToolError("Invalid step ID")
        if mode := log_mode(args):
            options = [f"--{mode}", "--json", "--limit", "30"]
            if "level" in args:
                options.extend(("--level", args["level"]))
            selection = ["--", step] if step is not None else []
            return self.runner.run(
                "log", *project.cli_args(args["workspaceId"]), *options, *selection
            )
        if not step and not query:
            raise ToolError("Provide stepId or query")
        guard = PathGuard(project.workspace(args["workspaceId"]))
        # Discover log paths with the CLI, then read just the requested byte range.
        listed = self.runner.run("log", *project.cli_args(args["workspaceId"]), "--json")
        matches = []
        max_bytes = min(args.get("maxBytes", 16384), 1024 * 1024)
        remaining = max_bytes
        offset = args.get("offset", 0)
        for record in listed:
            if "source" not in record or (step is not None and record.get("step") != step):
                continue
            path = guard.resolve(record["source"])
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                stream.seek(offset)
                if query:
                    text = _matching_lines(stream, query.casefold(), remaining)
                else:
                    text = stream.read(remaining).decode("utf-8", errors="replace")
            if text:
                matches.append(
                    {"path": record["source"], "text": text, "totalBytes": path.stat().st_size}
                )
                remaining -= len(text.encode("utf-8"))
            if remaining <= 0:
                break
        return {"offset": offset, "logs": matches}

    def param_list(self, args: Arguments) -> object:
        project_args = self.project(args).cli_args(args.get("workspaceId"))
        options = ["--all"] if args.get("all", "workspaceId" not in args) else []
        if step := args.get("step"):
            options.append(f"--step={step}")
        return self.runner.run("param", "list", *project_args, *options, "--json")

    def param_diff(self, args: Arguments) -> Any:
        if "workspaceId" not in args:
            return self.param_list(args)
        rows = self.runner.run(
            "param", "diff", *self.project(args).cli_args(args["workspaceId"]), "--json"
        )
        if step := args.get("step"):
            rows = [
                row for row in rows if row.get("param", "").startswith((f"{step}:", f"{step}."))
            ]
        return rows

    def mpc_validate(self, args: Arguments) -> object:
        return validate_mpc(self.project(args), args.get("rtl"))

    def compare_workspaces(self, args: Arguments) -> object:
        project = self.project(args)
        first = project.workspace(args["workspaceId"])
        second = project.workspace(args["otherWorkspaceId"])
        relative = "home/engineering-snapshot.json"
        return self.runner.run(
            "compare",
            "run",
            "--baseline",
            str(PathGuard(first).resolve(relative)),
            "--current",
            str(PathGuard(second).resolve(relative)),
            "--json",
        )

    def fe_check(self, args: Arguments) -> object:
        fe = self.optional_tools["ecc_fe"]
        assert fe is not None
        return local_fe.call_fe(self.project(args), self.runner, fe, args)

    def geom_probe(self, args: Arguments) -> object:
        probe = self.optional_tools["chipgeom_probe_cli"]
        assert probe is not None
        path = PathGuard(self.root).resolve(args["path"])
        return self.runner.run("--manifest", str(path), "--json", command=(probe,))

    def file_list(self, args: Arguments) -> object:
        return local_files.file_list(PathGuard(self.project(args).path), args)

    def file_read(self, args: Arguments) -> object:
        return local_files.file_read(PathGuard(self.project(args).path), args)

    def waveform_inspect(self, args: Arguments) -> object:
        return local_sim.waveform_inspect(PathGuard(self.project(args).path), args)

    def geometry_probe(self, args: Arguments) -> object:
        if probe := self.optional_tools.get("chipgeom_probe_cli"):
            return local_geometry.geometry_probe(self.project(args), self.runner, probe, args)
        return {"available": False, "reason": "chipgeom-probe-cli not found on PATH"}


def _matching_lines(stream: BinaryIO, query: str, limit: int) -> str:
    output = bytearray()
    for raw in stream:
        line = raw.decode("utf-8", errors="replace")
        if query in line.casefold():
            output.extend(line.encode("utf-8")[: limit - len(output)])
            if len(output) >= limit:
                break
    return output.decode("utf-8", errors="ignore").rstrip("\r\n")


def import_macro_content(
    runner: EccSubprocessRunner,
    content: str,
    args: list[str],
) -> object:
    with tempfile.TemporaryDirectory(prefix="ecc-macro-") as tmp:
        path = Path(tmp) / "macro_location.tcl"
        path.write_text(content, encoding="utf-8")
        return runner.run("macro", "import", *args, "--", str(path))
