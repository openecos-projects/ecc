"""Only declared, direct project children are eligible for cross-workspace analysis."""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .files import ArtifactTree
from .reader import PlacementResolver, Workspace, identifier, mapping, project_parameters, records


class QualityError(ValueError):
    def __init__(self, reason: str, code: str = "QUALITY_INVALID"):
        self.code = code
        super().__init__(reason)


@dataclass(frozen=True)
class Selection:
    current: str
    history: tuple[str, ...]
    total: int
    skipped: int
    truncated: bool


def _local_child(root: str, entry: dict) -> bool:
    """Support a read-only bind mount without ever opening the host's saved path."""
    key = entry["workspace_id"]
    raw_path = entry.get("workspace_path", key)
    if not isinstance(raw_path, str):
        return False
    path = Path(raw_path)
    if ".." in path.parts or "\x00" in raw_path:
        return False
    return path == (Path(root) / key if path.is_absolute() else Path(key))


class Project(ArtifactTree):
    def __init__(self, path: Path, *, placement_resolver: PlacementResolver | None = None):
        super().__init__(path)
        if self._stat(Path(".ecc-import-journal.json")) is not None:
            raise QualityError("Project import is in progress.", "QUALITY_STALE")
        self._record(Path(".ecc-import-journal.json"), None)
        self.document = mapping(self.read_json("project.json"))
        if (
            type(self.document.get("schema_version")) is not int
            or self.document["schema_version"] != 1
            or not isinstance(self.document.get("workspaces"), list)
        ):
            raise QualityError("Missing or invalid project manifest.", "QUALITY_UNAVAILABLE")
        self.params = project_parameters(self)
        self.resolver = placement_resolver
        entries = [
            row
            for row in records(self.document.get("workspaces"))
            if row.get("status") != "archived"
        ]
        self.total = len(entries)
        counts = Counter(
            row["workspace_id"] for row in entries if identifier(row.get("workspace_id"))
        )
        original = self.document.get("root_path") or str(path)
        if not isinstance(original, str):
            raise QualityError("Invalid project location.")
        self.workspaces = {
            row["workspace_id"]: row
            for row in entries
            if identifier(row.get("workspace_id"))
            and counts[row["workspace_id"]] == 1
            and _local_child(original, row)
            and not (path / row["workspace_id"]).is_symlink()
            and (path / row["workspace_id"]).is_dir()
        }

    def select(self, current: str | None, compare: str | None, limit: int) -> Selection:
        if current is None and len(self.workspaces) == 1:
            current = next(iter(self.workspaces))
        if current not in self.workspaces or not current:
            raise QualityError("Choose a declared project workspace.")
        if compare == current or compare is not None and compare not in self.workspaces:
            raise QualityError("Choose a distinct baseline in the same project.")
        if type(limit) is not int or not 1 <= limit <= 64:
            raise QualityError("History limit must be between 1 and 64.")
        others = [key for key in reversed(self.workspaces) if key != current]
        parent = self.workspaces[current].get("source_workspace_id")
        others.sort(
            key=lambda key: (
                key == compare,
                key == parent,
                str(
                    self.workspaces[key].get("updated_at")
                    or self.workspaces[key].get("created_at", "")
                ),
            ),
            reverse=True,
        )
        return Selection(
            current=current,
            history=tuple(others[:limit]),
            total=self.total,
            skipped=self.total - len(self.workspaces),
            truncated=len(others) > limit,
        )

    def workspace(self, key: str) -> Workspace:
        return Workspace(
            self.path / key,
            key,
            self.workspaces[key],
            self.document,
            placement_resolver=self.resolver,
            project_params=self.params,
        )
