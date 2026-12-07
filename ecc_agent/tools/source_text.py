"""Shared validation and response shaping for project source text."""

from pathlib import PurePosixPath

from ecc_agent.mcp.registry import Arguments, ToolError

TEXT_SUFFIXES = frozenset(
    [".v", ".sv", ".vh", ".svh", ".f", ".flist", ".sdc", ".tcl", ".json", ".toml", ".md", ".txt"]
)
RTL_SUFFIXES = frozenset({".v", ".sv"})
MAX_TEXT_BYTES = 2 * 1024 * 1024


def source_path(value: str, *, patch: bool = False) -> str:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in value:
        raise ToolError("Expected a project-relative path without traversal")
    if patch and path.name.casefold() in {"ecc.toml", "project.json"}:
        raise ToolError(f"Cannot patch protected file: {path.name}")
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise ToolError("Unsupported text file extension")
    return path.as_posix()


def validate_text(content: str) -> str:
    if "\0" in content:
        raise ToolError("Binary files are not supported")
    if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ToolError("Source file exceeds the text size limit")
    return content


def text_slice(path: str, content: str, args: Arguments) -> Arguments:
    lines = validate_text(content).splitlines(keepends=True)
    start = args.get("startLine", 1)
    window = lines[start - 1 : start - 1 + args.get("maxLines", 200)]
    raw = "".join(window).encode("utf-8")
    limit = args.get("maxBytes", 8192)
    excerpt = raw[:limit].decode("utf-8", errors="ignore")
    count = len(excerpt.splitlines())
    return {
        "path": path,
        "startLine": start,
        "endLine": start + count - 1,
        "totalLines": len(lines),
        "truncated": len(raw) > limit or start + len(window) - 1 < len(lines),
        "content": excerpt,
    }


def patch_input(args: Arguments) -> tuple[str, bool]:
    path = source_path(args["path"], patch=True)
    full = "content" in args
    fields = {"oldText", "newText"} & args.keys()
    if (full and fields) or (not full and (len(fields) != 2 or not args["oldText"])):
        raise ToolError("Provide content or both oldText (non-empty) and newText")
    return path, full


def patched_text(args: Arguments, current: str = "") -> tuple[str, int]:
    validate_text(current)
    if "content" in args:
        return validate_text(args["content"]), 0
    old, new = args["oldText"], args["newText"]
    count = current.count(old)
    if count == 0:
        raise ToolError("oldText was not found")
    if count > 1 and not args.get("replaceAll"):
        raise ToolError(f"oldText appears {count} times. Set replaceAll to replace every match.")
    return validate_text(current.replace(old, new)), count


def patch_result(path: str, content: str, replacements: int) -> Arguments:
    return {
        "path": path,
        "ok": True,
        "replacements": replacements,
        "totalLines": len(content.splitlines()),
    }
