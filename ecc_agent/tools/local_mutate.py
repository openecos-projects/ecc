"""Local mutations for candidate runs, project files, and workspace configuration."""

import uuid

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard, PolicyTier, is_candidate_workspace, json_text, read_object

from . import local_files, local_sim
from .local_project import LocalProject
from .local_read import LocalRead, import_macro_content

_SKIP_PLOTS = "flow.skip_display_plots"
_DISPLAY_PARAMS = {_SKIP_PLOTS, "geometry.snapshot", "geometry.clock_tree", "replay.enabled"}


def _options(args: Arguments, names: dict[str, str]) -> list[str]:
    return [f"--{flag}={args[key]}" for key, flag in names.items() if key in args]


def _assignments(args: Arguments) -> list[str]:
    return [
        f"--{operation}={value}"
        for operation in ("set", "unset")
        for value in args.get(operation + "s", [])
    ]


class LocalMutate:
    def __init__(self, read: LocalRead, policy: PolicyTier):
        self.read = read
        self.runner = read.runner
        self.policy = policy

    def file_patch(self, args: Arguments) -> object:
        return local_files.file_patch(PathGuard(self.read.project(args).path), args)

    def sim_run(self, args: Arguments) -> object:
        return local_sim.sim_run(PathGuard(self.read.project(args).path), args)

    def candidate_create(self, args: Arguments, *, pin_revision: bool = False) -> Arguments:
        project = self.read.project(args)
        source = args["workspaceId"]
        project.workspace(source)
        candidate = PathGuard.workspace_id(
            args.get("candidateId") or f"cand_{uuid.uuid4().hex[:12]}"
        )
        if not is_candidate_workspace(candidate) and self.policy == PolicyTier.CANDIDATE:
            raise ToolError("Use a cand_ or ecc_cand_ prefix for a new candidate")
        self.ensure_candidate_available(project, candidate)
        sets = list(args.get("sets", []))
        if not any(value.split("=", 1)[0].strip() == _SKIP_PLOTS for value in sets):
            sets.append(f"{_SKIP_PLOTS}={json_text(args.get('skipDisplayPlots', True))}")
        created = self.runner.run(
            "workspace",
            "fork",
            *project.cli_args(),
            *_options(args, {"from": "from", "to": "to"}),
            "--json",
            "--",
            source,
            candidate,
        )
        registered = self.read.project(args)
        if pin_revision:
            if registered.workspace(candidate) != project.path / candidate:
                raise ToolError("Fork registered an unexpected candidate directory")
            self.validate_candidate(registered, candidate)
        try:
            patch = {"workspaceId": candidate, "sets": sets}
            if pin_revision:
                patch["expectedRevision"] = created[0]["workspace_revision"]
            changes = self._apply(registered, patch)
        except (OSError, ValueError) as exc:
            # The fork committed before the patch. Remove only the revision
            # created here, so an intervening edit or run keeps its workspace.
            revision = created[0]["workspace_revision"]
            try:
                self.delete_candidate(project, candidate, revision)
            except (OSError, ValueError) as cleanup:
                raise ToolError(
                    f"Candidate {candidate} remains after parameter failure: {exc}. {cleanup}"
                ) from cleanup
            raise ToolError(f"Candidate configuration failed and was rolled back: {exc}") from exc
        result = {"candidateId": candidate, "workspace": created, "parameters": changes}
        if "label" in args:
            result["label"] = args["label"]
        return result

    @staticmethod
    def ensure_candidate_available(project: LocalProject, candidate: str) -> None:
        target_path = project.path / candidate
        target = project.guard.resolve(target_path)
        if (
            target_path.is_symlink()
            or target.exists()
            or any(entry["workspace_id"] == candidate for entry in project.workspaces)
        ):
            raise ToolError("Candidate workspace already exists")

    def delete_candidate(self, project: LocalProject, candidate: str, revision: int) -> None:
        self.runner.run(
            "workspace",
            "delete",
            *project.cli_args(),
            "--delete-directory",
            "--no-wait",
            f"--expected-revision={revision}",
            "--plain",
            "--",
            candidate,
            plain=True,
        )

    def candidate_run_args(self, project: LocalProject, args: Arguments) -> list[str]:
        candidate = args["candidateId"]
        self.validate_candidate(project, candidate)
        options = _options(args, {"from": "from", "to": "to", "only": "only"})
        options.extend(f"--{key}" for key in ("resume", "force") if args.get(key))
        if not options:
            options.append("--resume")
        return ["run", *project.cli_args(candidate), *options, "--plain"]

    def candidate_run(self, args: Arguments) -> Arguments:
        command = self.candidate_run_args(self.read.project(args), args)
        output = self.runner.run(*command, plain=True, timeout=3600)
        return {"workspaceId": args["candidateId"], "output": output}

    def candidate_adopt(self, args: Arguments) -> object:
        project = self.read.project(args)
        candidate, workspace = args["candidateId"], args["workspaceId"]
        self.validate_candidate(project, candidate)
        destination = project.workspace(workspace)
        if project.entry(candidate).get("source_workspace_id") != workspace:
            raise ToolError("Candidate must be forked from the destination workspace")
        if project.entry(workspace).get("status") == "archived":
            raise ToolError("The destination workspace is archived")
        revision = args.get("expectedRevision")
        if revision is not None or not args.get("dryRun"):
            snapshot = PathGuard(destination).resolve("home/engineering-snapshot.json")
            current = read_object(snapshot)["workspaceRevision"]
            if revision is not None and current != revision:
                raise ToolError("Workspace revision changed")
            revision = current
        candidate_overrides = {
            row["param"]: row["value"]
            for row in self.read.param_diff({**args, "workspaceId": candidate})
            if "param" in row
        }
        source_overrides = {
            row["param"]: row["value"] for row in self.read.param_diff(args) if "param" in row
        }
        available = candidate_overrides.keys() | source_overrides.keys()
        keys = args.get("keys", sorted(available))
        unknown = set(keys) - available
        if unknown:
            raise ToolError(f"Unknown workspace overrides: {', '.join(sorted(unknown))}")
        if not args.get("includeDisplayParams"):
            keys = [
                key for key in keys if key not in _DISPLAY_PARAMS and not key.endswith(".plot_flag")
            ]
        sets, unsets = [], []
        for key in dict.fromkeys(keys):
            if key not in candidate_overrides:
                unsets.append(key)
            elif key not in source_overrides or source_overrides[key] != candidate_overrides[key]:
                value = candidate_overrides[key]
                literal = value if isinstance(value, str) else json_text(value)
                sets.append(f"{key}={literal}")
        if args.get("dryRun") or not (sets or unsets):
            return {
                "workspaceId": workspace,
                "candidateId": candidate,
                "sets": sets,
                "unsets": unsets,
                "dryRun": args.get("dryRun", False),
            }
        return self._apply(
            project, {**args, "sets": sets, "unsets": unsets, "expectedRevision": revision}
        )

    def param_apply(self, args: Arguments) -> object:
        return self._apply(self.read.project(args), args)

    def _apply(self, project: LocalProject, args: Arguments) -> object:
        return self.runner.run(
            "param",
            "apply",
            *project.cli_args(args["workspaceId"]),
            *_assignments(args),
            *_options(args, {"expectedRevision": "expected-revision", "step": "step"}),
            "--json",
        )

    def macro_manage(self, args: Arguments) -> object:
        project = self.read.project(args)
        common = [*project.cli_args(args["workspaceId"]), "--json"]
        action = args["action"]
        if action == "show":
            return self.runner.run("macro", "show", *common)
        if action == "import":
            common += _options(args, {"expectedRevision": "expected-revision"})
            if args.get("commitStepOutput"):
                common.append("--commit-step-output")
            if "path" in args and "content" not in args:
                path = project.guard.resolve(project.path / args["path"])
                return self.runner.run("macro", "import", *common, "--", str(path))
            if "content" in args and "path" not in args:
                return import_macro_content(self.runner, args["content"], common)
            raise ToolError("Provide exactly one of path or content for macro import")
        needed = ("instance", "x", "y", "orientation") if action == "set" else ("instance",)
        if any(key not in args for key in needed):
            raise ToolError(f"Macro {action} requires {', '.join(needed)}")
        if "expectedRevision" in args or args.get("commitStepOutput"):
            raise ToolError("Revision and commit controls are available for local macro import")
        return self.runner.run(
            "macro",
            action,
            *common,
            *_options(args, {"x": "x", "y": "y", "orientation": "orient"}),
            "--",
            args["instance"],
        )

    def validate_candidate(self, project: LocalProject, workspace: str) -> None:
        path = project.workspace(workspace)
        if not is_candidate_workspace(workspace, project.path):
            raise ToolError("The workspace is not a candidate")
        if project.entry(workspace).get("status") == "archived":
            raise ToolError("The candidate is archived")
        for other in project.workspaces:
            other_id = other["workspace_id"]
            if other_id == workspace:
                continue
            other_path = project.workspace(other_id)
            if path.is_relative_to(other_path) or other_path.is_relative_to(path):
                raise ToolError("The candidate shares a directory with another workspace")
