"""Policy tiers, local path containment, and JSON output bounds."""

import json
import re
from contextvars import ContextVar
from enum import IntEnum
from pathlib import Path
from typing import Any


class PolicyTier(IntEnum):
    READ_ONLY = 0
    CANDIDATE = 1
    WORKSPACE_WRITE = 2


def parse_policy(raw: str) -> PolicyTier:
    try:
        return PolicyTier[raw.upper().replace("-", "_")]
    except KeyError:
        raise ValueError(f"Unknown policy: {raw}") from None


class PathGuard:
    def __init__(self, allowed_root: Path | str):
        self.allowed_root = Path(allowed_root).resolve()

    def resolve(self, path: Path | str) -> Path:
        if "\0" in str(path):
            raise ValueError("Paths cannot contain NUL bytes")
        try:
            resolved = (self.allowed_root / path).resolve(strict=False)
        except RuntimeError:
            raise ValueError(f"Cannot resolve path: {path}") from None
        if not resolved.is_relative_to(self.allowed_root):
            raise ValueError(f"Path escapes the allowed root: {path}")
        return resolved

    def resolve_unlinked(self, path: Path | str) -> Path:
        candidate = self.allowed_root / path
        if ".." in candidate.parts or not candidate.is_relative_to(self.allowed_root):
            raise ValueError(f"Path escapes the allowed root or contains traversal: {path}")
        current = self.allowed_root
        for part in candidate.relative_to(self.allowed_root).parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f"Symbolic links are not allowed: {path}")
        return self.resolve(candidate)

    @staticmethod
    def workspace_id(name: str) -> str:
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name) is None:
            raise ValueError("Invalid workspace ID")
        return name


def read_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def is_candidate_record(name: str, record: dict[str, Any]) -> bool:
    if record.get("status") == "baseline" or record.get("baseline") is True:
        return False
    tags = record.get("tags")
    return (
        name.startswith(("cand_", "ecc_cand_"))
        or (isinstance(tags, list) and "ai_candidate" in tags)
        or bool(record.get("source_workspace_id"))
    )


def is_candidate_workspace(name: str, project_root: Path | str | None = None) -> bool:
    PathGuard.workspace_id(name)
    if project_root is not None:
        manifest = PathGuard(project_root).resolve("project.json")
        if manifest.is_file():
            project = read_object(manifest)
            if (project.get("qor_baseline") or {}).get("workspace_id") == name:
                return False
            for record in project.get("workspaces", []):
                if record.get("workspace_id") == name:
                    return is_candidate_record(name, record)
    return is_candidate_record(name, {})


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


MAX_TOOL_BYTES = 16 * 1024
wire_request_id: ContextVar[object] = ContextVar("wire_request_id", default="0" * 36)


class OutputBudgeter:
    def __init__(self, max_bytes: int = 16384):
        if max_bytes < 1024:
            raise ValueError("max_bytes must be at least 1024")
        self.max_bytes = min(max_bytes, MAX_TOOL_BYTES)

    def fits_wire_budget(self, text: str) -> bool:
        response = {
            "jsonrpc": "2.0",
            "id": wire_request_id.get(),
            "result": {"content": [{"type": "text", "text": text}], "isError": False},
        }
        return len(json_text(response).encode("utf-8")) + 25 <= self.max_bytes  # stdio framing

    def encode(self, value: object) -> str:
        serialized = json_text(value)
        raw = serialized.encode("utf-8")
        if len(raw) <= self.max_bytes and self.fits_wire_budget(serialized):
            return serialized
        result = {
            "truncated": True,
            "original_bytes": len(raw),
            "max_bytes": self.max_bytes,
            "data": "",
            "hint": "JSON preview. Narrow the request or increase --max-output-bytes.",
        }
        lo, hi = 0, min(len(raw), self.max_bytes)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            result["data"] = raw[:mid].decode("utf-8", errors="ignore")
            if self.fits_wire_budget(json_text(result)):
                lo = mid
            else:
                hi = mid - 1
        result["data"] = raw[:lo].decode("utf-8", errors="ignore")
        return json_text(result)
