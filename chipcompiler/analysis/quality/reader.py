"""Workspace facts from the ledger, scoped to one immutable read attempt."""

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Callable
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import Final, TypeGuard

from chipcompiler.analysis.qor.physical import count
from chipcompiler.data.artifacts.manifest import HEAD_NAME, MANIFEST_NAME, parse_manifest_bytes
from chipcompiler.data.handshake.codec import RSP_FILE, parse_response_bytes
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.signoff.lineage import inherited_directory, original_outputs, response_paths
from chipcompiler.data.workspace.provenance import UPSTREAM_PROVENANCE_FILENAME
from chipcompiler.diagnostics.core.model import WorkspaceError

from .files import MIB, ArtifactTree

EVIDENCE_FILE: Final = "params.json"
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
PlacementResolver = Callable[[dict, dict, str | None], dict]


def step_identifier(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and identifier(value.replace("@", "_"))


def identifier(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and ".." not in value and bool(_IDENTIFIER.fullmatch(value))


def mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def records(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def project_parameters(tree: ArtifactTree) -> dict:
    raw = tree.read_bytes("ecc.toml")
    if raw:
        try:
            return mapping(tomllib.loads(raw.decode()).get("params"))
        except (ValueError, RecursionError):
            pass
    return {}


class Workspace(ArtifactTree):
    def __init__(
        self,
        path: Path,
        workspace_id: str,
        entry: dict,
        project: dict,
        *,
        placement_resolver: PlacementResolver | None = None,
        project_params: dict | None = None,
    ):
        super().__init__(Path(path))
        self.workspace_id = workspace_id
        self.entry = entry
        self.project = project
        self.placement_resolver = placement_resolver
        self.project_params = (
            project_params
            if project_params is not None
            else project_parameters(ArtifactTree(self.path.parent))
        )
        self.issues: list[dict] = []
        self._validity: dict[str, bool] = {}

    def read_bytes(self, relative: Path | str, *, limit: int = 4 * MIB) -> bytes | None:
        data = super().read_bytes(relative, limit=limit)
        key = Path(relative)
        # File-level metrics and previews are not in the native output manifest.
        # A previous attempt can leave one of these files on disk after a rerun.
        if data and (
            len(key.parts) > 2
            and key.parts[1] in ("analysis", "feature")
            or len(key.parts) == 2
            and key.name == EVIDENCE_FILE
        ):
            request = Path(key.parts[0]) / "req.json"
            if request not in self._tracked:
                self._record(request, self._stat(request))
            started = self._tracked[request]
            actual = self._tracked[key]
            if started and actual and actual[3] < started[3]:
                self.issue("stale_artifact", str(key))
                return None
        return data

    @cached_property
    def flow(self) -> dict:
        return mapping(self.read_json("home/flow.json"))

    @cached_property
    def run_meta(self) -> dict:
        run = self.flow.get("run_id")
        if not identifier(run):
            return {}
        row = mapping(self.read_json(Path("log") / f"{run}.run.json"))
        if row and (row.get("run_id") != run or row.get("workspace_id") != self.workspace_id):
            self.issue("run_mismatch", "run")
            return {}
        return row

    @cached_property
    def _run_events(self) -> tuple[dict, dict[str, tuple[str, str]]]:
        run = self.flow.get("run_id")
        if not identifier(run):
            return {}, {}
        return self._read_events(run, 4 * MIB)

    def _read_events(self, run: str, limit: int) -> tuple[dict, dict[str, tuple[str, str]]]:
        """Keep a single bounded read. Only this run's own completions attest its results."""
        raw = self.read_bytes(Path("log") / f"{run}.events.jsonl", limit=limit)
        started: dict = {}
        finished: dict[str, tuple[str, str]] = {}
        for line in BytesIO(raw or b""):
            if b'"run.started"' not in line and b'"step.finished"' not in line:
                continue
            try:
                event = mapping(json.loads(line))
            except (RecursionError, ValueError):
                return started, {}
            if event.get("run_id") != run:
                continue
            data = mapping(event.get("data"))
            if event.get("event") == "run.started":
                started = data
                finished.clear()
            elif event.get("event") == "step.finished" and started:
                name, tool = event.get("step"), event.get("tool")
                attempt = data.get("active_generation_id")
                if not step_identifier(name):
                    continue
                finished.pop(name, None)
                if data.get("status") == "success" and identifier(tool) and identifier(attempt):
                    finished[name] = (tool, attempt)
        return started, finished

    @cached_property
    def started(self) -> dict:
        return self._run_events[0]

    @property
    def executed_steps(self) -> frozenset[str]:
        """Exclude skipped, inherited and superseded generations, including fork prefixes."""
        return self._matched_steps(self.started, self._run_events[1])

    def _matched_steps(self, start: dict, finished: dict) -> frozenset[str]:
        steps = start.get("steps")
        if not isinstance(steps, list) or not all(step_identifier(key) for key in steps):
            return frozenset()
        selected = set(steps)
        if len(steps) != len(selected) or not self.snapshot_current:
            return frozenset()
        return frozenset(
            step["name"]
            for step in self.steps
            if step["name"] in selected
            and step.get("state") == "Success"
            and finished.get(step["name"]) == (step.get("tool"), step.get("active_generation_id"))
            and self.generation_ok(step)
        )

    def _inherited_outputs(self, doc: dict, step: dict) -> dict[Path, int] | None:
        folder = self.step_dir(step)
        attempt = step.get("active_generation_id")
        if not folder or not identifier(attempt):
            return None
        source = inherited_directory(
            doc,
            self.steps,
            step=step["name"],
            directory=folder.name,
            generation_id=attempt,
            manifest_sha256=step.get("manifest_sha256"),
        )
        return self._sealed_outputs(step, source) if source else None

    def _inherited_response(self, doc: dict, step: dict) -> bool:
        """Check a sealed response locally, without reading its potentially large outputs."""
        files = self._inherited_outputs(doc, step)
        if files is None:
            return False
        # The execution layer verifies output bytes when pinning them. Check
        # only their local presence and length here, never the recorded path.
        for path, size in files.items():
            try:
                with self._open(path, size) as handle:
                    if os.fstat(handle.fileno()).st_size != size:
                        return False
            except (OSError, ValueError):
                return False
        return True

    def _sealed_outputs(self, step: dict, source: Path) -> dict[Path, int] | None:
        """Verify the sealed output names against a source label without opening it."""
        folder = self.step_dir(step)
        attempt = step.get("active_generation_id")
        if not folder or not identifier(attempt) or not self.generation_ok(step):
            return None
        generations = folder / ".generations"
        sealed = generations / attempt
        head = mapping(self.read_json(generations / HEAD_NAME, limit=MIB))
        raw = self.read_bytes(sealed / MANIFEST_NAME)
        data = self.read_bytes(sealed / RSP_FILE, limit=MIB)
        if not raw or not data:
            return None
        try:
            manifest = parse_manifest_bytes(raw)
            response = parse_response_bytes(data)
        except (WorkspaceError, ValueError, RecursionError):
            return None
        files = {item.relative_path: item for item in manifest.files}
        paths = response_paths(response)
        if (
            manifest.step_id != step["name"]
            or manifest.attempt_id != attempt
            or type(head.get("writer_generation")) is not int
            or manifest.writer_generation != head["writer_generation"]
            or manifest.manifest_sha256 != step["manifest_sha256"]
            or RSP_FILE not in files
            or files[RSP_FILE].size_bytes != len(data)
            or files[RSP_FILE].sha256 != hashlib.sha256(data).hexdigest()
            or response.step != step["name"]
            or response.attempt_id != attempt
            or response.status is not ResponseStatus.SUCCESS
            or response.tool != step.get("tool")
            or not original_outputs(paths, source)
        ):
            return None
        outputs = {}
        for path in paths:
            relative = path.relative_to(source)
            item = files.get(str(relative))
            if item is None:
                return None
            outputs[sealed / relative] = item.size_bytes
        return outputs

    @cached_property
    def recorded_workspace_path(self) -> Path | None:
        """Authenticate the old directory name of a copied project for comparison only."""
        key = self.workspace_id
        root = self.project.get("root_path")
        if (
            not identifier(key)
            or not isinstance(root, str)
            or not root.startswith("/")
            or root.startswith("//")
            or not Path(root).name
        ):
            return None
        original = Path(root) / key
        members = [
            row
            for row in records(self.project.get("workspaces"))
            if row.get("workspace_id") == key or row.get("workspace_path") == str(original)
        ]
        if (
            type(self.project.get("schema_version")) is not int
            or self.project["schema_version"] != 1
            or self.entry.get("workspace_id") != key
            or self.path.name != key
            or original == self.path
            or ".." in original.parts
            or "\0" in root
            or str(original.parent) != root
            or members != [self.entry]
            or self.entry.get("status") == "archived"
            or self.entry.get("workspace_path") != str(original)
            or self.run_meta.get("workspace_id") != key
            or self.started.get("workspace_id", key) != key
        ):
            return None
        # Only the current run can attest this workspace's old root. The
        # retained prefix of a fork was produced under an ancestor's name.
        executed = self.executed_steps
        if not executed or self._run_events[1].keys() != executed:
            return None
        selected = set(self.started["steps"])
        witnessed = False
        for step in self.steps:
            name = step["name"]
            if step.get("state") != "Success":
                continue
            if name not in selected:
                # An omitted receipt is not a fork. Each retained step must
                # still have an independent, generation-bound original name.
                if self._inherited_outputs(self._continuation, step) is None:
                    return None
                continue
            folder = self.step_dir(step)
            if name not in executed or folder is None:
                return None
            request = mapping(self.read_json(folder / "req.json", limit=MIB))
            if (
                request.get("workspace_directory") != str(original)
                or request.get("step_directory") != folder.name
                or request.get("step") != name
                or request.get("tool") != step.get("tool")
                or request.get("attempt_id") != step.get("active_generation_id")
            ):
                return None
            outputs = self._sealed_outputs(step, original / folder)
            if outputs is None:
                return None
            witnessed |= bool(outputs)
        return original if witnessed else None

    @cached_property
    def _continuation(self) -> dict:
        source = self.entry.get("source_workspace_id")
        branch = mapping(self.entry.get("branch_from"))
        if not identifier(source) or source != branch.get("source_workspace_id"):
            return {}
        doc = mapping(self.read_json(Path("home") / UPSTREAM_PROVENANCE_FILENAME, limit=MIB))
        if doc.get("source_workspace_id") != source or doc.get("entry_step") != branch.get(
            "source_step"
        ):
            return {}
        return doc

    @cached_property
    def inherited_starts(self) -> dict[str, dict]:
        """Match a continuation's immutable prefix to its retained original run logs."""
        doc = self._continuation
        if not doc:
            return {}
        source = doc["source_workspace_id"]
        inherited = mapping(doc.get("inherited_steps"))
        members = {
            row["workspace_id"]
            for row in records(self.project.get("workspaces"))
            if identifier(row.get("workspace_id")) and row.get("status") != "archived"
        }
        if source not in members or any(
            hop.get("workspace_id") == self.workspace_id
            for hop in records(doc.get("lineage_chain"))
        ):
            return {}
        pending = {}
        executed = self.executed_steps
        for step in self.steps:
            name = step["name"]
            if name not in inherited or step.get("state") != "Success" or name in executed:
                continue
            prior = mapping(inherited[name])
            owner = prior.get("source_workspace_id")
            if (
                not identifier(owner)
                or owner not in members
                or not self._inherited_response(doc, step)
            ):
                return {}
            pending[name] = owner
        if not pending:
            return {}
        # One aggregate byte budget for the entire retained history. No upstream
        # path from the document is opened, including those in relocated projects.
        remaining = 4 * MIB
        suffix = ".events.jsonl"
        result: dict[str, dict] = {}
        for path, size in self.entries("log") or ():
            run = path.name.removesuffix(suffix)
            if run == path.name or run == self.flow.get("run_id") or not identifier(run):
                continue
            if size is None or size > remaining:
                return {}
            start, finished = self._read_events(run, size)
            remaining -= size
            for name in self._matched_steps(start, finished).intersection(pending):
                if name in result:
                    # Two different runs cannot both have produced this generation.
                    return {}
                if start.get("workspace_id", pending[name]) != pending[name]:
                    return {}
                result[name] = start
        return result

    @cached_property
    def snapshot(self) -> dict:
        return mapping(self.read_json("home/engineering-snapshot.json"))

    @cached_property
    def qor(self) -> dict:
        return mapping(self.read_json("home/qor_report.json"))

    @cached_property
    def checklist(self) -> dict:
        return mapping(self.read_json("home/checklist.json"))

    @cached_property
    def revision(self) -> int:
        rev = self.snapshot.get("workspaceRevision")
        return rev if type(rev) is int and 0 <= rev < 2**53 else 0

    @cached_property
    def steps(self) -> list[dict]:
        return [s for s in records(self.flow.get("steps")) if step_identifier(s.get("name"))]

    def step(self, name: str) -> dict | None:
        return next((step for step in self.steps if step["name"] == name), None)

    def step_dir(self, step: dict) -> Path | None:
        folder = step.get("directory")
        return Path(folder) if step_identifier(folder) else None

    def issue(self, code: str, source: str, step: str | None = None) -> None:
        if len(self.issues) >= 128:
            return
        if Path(source).is_absolute() or ".." in Path(source).parts:
            source = "workspace"
        row = {"code": code, "step": step, "source": source[:256]}
        if row not in self.issues:
            self.issues.append(row)

    @cached_property
    def _snapshot_steps(self) -> dict[str, dict]:
        return {
            s["name"]: s
            for s in records(mapping(self.snapshot.get("flow")).get("steps"))
            if step_identifier(s.get("name"))
        }

    @cached_property
    def snapshot_current(self) -> bool:
        flow = mapping(self.snapshot.get("flow"))
        return (
            self.snapshot.get("workspaceId") == self.workspace_id
            and self.revision > 0
            and all(
                flow.get(field) == self.flow.get(field)
                for field in ("run_id", "step_results_digest")
            )
            and len(self.steps) == len(self._snapshot_steps)
            and all(
                self._agrees(step, self._snapshot_steps.get(step["name"], {}))
                for step in self.steps
            )
        )

    @staticmethod
    def _agrees(step: dict, other: dict) -> bool:
        keys = ("tool", "state", "active_generation_id", "manifest_sha256")
        return all(step.get(key) == other.get(key) for key in keys)

    def generation_ok(self, step: dict) -> bool:
        """Committed generation is authoritative. Legacy records stay observational."""
        name = step.get("name")
        if not step_identifier(name) or step.get("state") != "Success":
            return False
        if name not in self._validity:
            self._validity[name] = self._validate_generation(step)
            if not self._validity[name]:
                self.issue("generation_mismatch", "home/flow.json", name)
        return self._validity[name]

    def _validate_generation(self, step: dict) -> bool:
        folder = self.step_dir(step)
        if folder is None:
            return False
        attempt = step.get("active_generation_id")
        expected = step.get("manifest_sha256")
        request = mapping(self.read_json(folder / "req.json", limit=MIB))
        if request.get("attempt_id") and request["attempt_id"] != attempt:
            return False
        state = mapping(self.read_json(folder / "state.json"))
        if state and (state.get("step") != step["name"] or not self._agrees(step, state)):
            return False
        generations = folder / ".generations"
        head = mapping(self.read_json(generations / HEAD_NAME))
        if not attempt and not expected and not head:
            if self.flow.get("schema_version") == 3:
                return False
            self.issue("legacy_generation", "home/flow.json", step["name"])
            return bool(state)
        if not state or not identifier(attempt) or not isinstance(expected, str):
            return False
        if (
            head.get("step_id") != step["name"]
            or head.get("active_generation_id") != attempt
            or head.get("manifest_sha256") != expected
        ):
            return False
        return self.digest(generations / attempt / MANIFEST_NAME) == expected


def quantity(value: object) -> int | None:
    number = count(value)
    return number if number is not None and number < 2**53 else None


_PATH_LIKE = re.compile(
    r"""(?:^|[\s"'(<\[{=:,])(?:/|[a-zA-Z]:[/\\]|\\\\|~[/\\]|file:)|(?:^|[/\\])\.\.(?:$|[/\\])""",
    re.IGNORECASE,
)


def label(value: object, *, limit: int = 128) -> str | None:
    """Preserve hierarchical pin/net names, never expose a host file location."""
    if (
        isinstance(value, str)
        and value.strip()
        and len(value) <= limit
        and value.isprintable()
        and not _PATH_LIKE.search(value)
    ):
        return value
    return None
