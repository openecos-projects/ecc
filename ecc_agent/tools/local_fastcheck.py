"""Run RTL linters against an isolated snapshot of the project sources."""

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import OutputBudgeter, PathGuard, json_text

from .local_files import read_text, walk_files
from .local_project import LocalProject
from .source_text import RTL_SUFFIXES, source_path, validate_text

_HEADERS = {".vh", ".svh"}
_VERILATOR = re.compile(
    r"^%(?P<severity>Error|Warning)(?:-(?P<code>[\w-]+))?: "
    r"(?P<file>.+?):(?P<line>\d+)(?::(?P<column>\d+))?:\s*(?P<message>.*)$"
)
_SLANG = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+)(?::(?P<column>\d+))?: "
    r"(?P<severity>error|fatal error|warning): (?P<message>.*)$"
)


def discover(engine: str) -> str | None:
    root = Path("/opt/ecos/fastcheck")
    paths = [
        root / engine / "bin" / engine,
        root / engine / engine,
        root / "bin" / engine,
        root / engine,
    ]
    if suite := os.environ.get("CHIPCOMPILER_OSS_CAD_DIR"):
        paths.append(Path(suite) / "bin" / engine)
    paths.append(Path("/opt/ecos/oss-cad-suite/bin") / engine)
    for path in paths:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.absolute())
    return shutil.which(engine)


def _rtl_path(guard: PathGuard, name: str) -> Path:
    path = guard.resolve_unlinked(source_path(name))
    if path.suffix.lower() not in RTL_SUFFIXES:
        raise ToolError(f"Expected a project-relative RTL file: {name}")
    return path.relative_to(guard.allowed_root)


def _inputs(project: LocalProject, args: Arguments, guard: PathGuard):
    config = guard.resolve_unlinked("ecc.toml")
    design = tomllib.loads(read_text(config)).get("design", {}) if config.is_file() else {}
    base = project.manifest.get("base_design", {})
    top = args.get("topModule", design.get("top", base.get("top_module")))
    if top is not None and (not isinstance(top, str) or top.startswith("-")):
        raise ToolError("Invalid topModule")
    names = args.get(
        "rtlFiles",
        design.get(
            "rtl", base.get("rtl_list") or base.get("origin_filelist") or base.get("origin_verilog")
        ),
    )
    if names is None:
        names = [
            str(p.relative_to(project.path))
            for p in walk_files(guard, guard.resolve_unlinked("rtl"))
            if p.suffix.lower() in RTL_SUFFIXES
        ]
    files: list[Path] = []
    includes: list[Path] = []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ToolError("Expected a list of configured RTL paths")
    for name in names:
        path = Path(name)
        if "rtlFiles" not in args and path.suffix.lower() in {".f", ".fl", ".filelist", ".flist"}:
            for line in read_text(guard.resolve_unlinked(path)).splitlines():
                for token in shlex.split(line.split("//", 1)[0], comments=True):
                    if token.startswith("+incdir+"):
                        includes.extend(
                            guard.resolve_unlinked(path.parent / d).relative_to(project.path)
                            for d in token[8:].split("+")
                            if d
                        )
                    else:
                        files.append(_rtl_path(guard, str(path.parent / token)))
        else:
            files.append(_rtl_path(guard, name))
    overrides = {
        _rtl_path(guard, entry["path"]): validate_text(entry["content"])
        for entry in args.get("overrides", [])
    }
    if "rtlFiles" not in args:
        files.extend(overrides)
    return list(dict.fromkeys(files)), includes, overrides, top


def _stage(
    guard: PathGuard,
    root: Path,
    files: list[Path],
    includes: list[Path],
    overrides: dict[Path, str],
):
    # Source includes may themselves be .v files. Keep the layout, but only
    # pass the selected compilation units as positional arguments to the CLI.
    sources = set(files) | overrides.keys()
    directories = {Path("rtl"), *includes, *(p.parent for p in files)}
    for directory in sorted(directories):
        if any(parent in directories for parent in directory.parents):
            continue
        for p in walk_files(guard, guard.resolve_unlinked(directory)):
            if p.suffix.lower() in RTL_SUFFIXES | _HEADERS:
                sources.add(p.relative_to(guard.allowed_root))
    for p in sorted(sources):
        target = root / p
        target.parent.mkdir(parents=True, exist_ok=True)
        if p in overrides:
            target.write_bytes(overrides[p].encode())
        else:
            source = guard.resolve_unlinked(p)
            if not source.is_file():
                raise ToolError(f"Expected an existing RTL file: {p}")
            shutil.copyfile(source, target)
    return list(
        dict.fromkeys(
            [
                *includes,
                *(p.parent for p in files),
                *(p.parent for p in sorted(sources) if p.suffix.lower() in _HEADERS),
            ]
        )
    )


def _diagnostic(engine: str, root: Path, data: Arguments) -> Arguments:
    path = Path(data.get("file") or ".")
    file = path.relative_to(root) if path.is_relative_to(root) else path
    row = {
        "engine": engine,
        "file": str(file) if not file.is_absolute() else file.name,
        "severity": "error"
        if data["severity"].lower() in {"error", "fatal", "fatal error"}
        else data["severity"].lower(),
        "message": data["message"][:512],
    }
    for key in ("line", "column", "endColumn"):
        if data.get(key) is not None:
            row[key] = int(data[key])
    if data.get("code"):
        row["code"] = data["code"]
    return row


def parse_stderr(engine: str, stderr: str, root: Path) -> list[Arguments]:
    pattern = _VERILATOR if engine == "verilator" else _SLANG
    return [
        _diagnostic(engine, root, m.groupdict())
        for line in stderr.splitlines()
        if (m := pattern.match(line))
    ]


def parse_slang(rows: list[Arguments], root: Path) -> list[Arguments]:
    result = []
    for row in rows:
        location: Arguments = {}
        if match := re.fullmatch(r"(.+):(\d+):(\d+)", row.get("location", "")):
            location = dict(zip(("file", "line", "column"), match.groups(), strict=True))
        if ranges := row.get("ranges"):
            location.update(ranges[0].get("start", {}))
            location["endColumn"] = ranges[0].get("end", {}).get("column")
        result.append(_diagnostic("slang", root, {**row, **location}))
    return result


def _run(
    engine: str,
    binary: str | None,
    root: Path,
    files: list[Path],
    includes: list[Path],
    top: str | None,
):
    status: Arguments = {
        "engine": engine,
        "available": bool(binary),
        "passed": False,
        "durationMs": 0,
        "exitCode": None,
    }
    if not binary:
        return status, []
    started = time.monotonic()
    diag = root.parent / "diagnostics.json"
    if engine == "slang":
        argv = [binary, "--lint-only", "--error-limit", "50", "--diag-json", str(diag)]
        if top:
            argv.extend(["--top", top])
        for directory in includes:
            argv.extend(["-I", str(root / directory)])
    else:
        argv = [binary, "--lint-only", "--no-timing", "-Wall", "-Wno-DECLFILENAME"]
        if top:
            argv.extend(["--top-module", top])
        argv.extend(f"-I{root / directory}" for directory in includes)
    argv.extend(str(root / p) for p in files)
    rows = []
    try:
        run = subprocess.run(
            argv,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
            encoding="utf-8",
            errors="replace",
        )
        status.update(exitCode=run.returncode, passed=run.returncode == 0)
        if engine == "slang" and diag.exists() and (data := diag.read_text().strip()):
            rows = parse_slang(json.loads(data), root)
        if not rows:
            rows = parse_stderr(engine, run.stderr, root)
        if not rows and run.returncode:
            rows = [
                _diagnostic(
                    engine,
                    root,
                    {"severity": "error", "message": run.stderr.strip() or "Lint failed"},
                )
            ]
    except subprocess.TimeoutExpired:
        rows = [
            _diagnostic(
                engine, root, {"severity": "error", "message": "Lint timed out after 15 seconds"}
            )
        ]
    status["durationMs"] = round((time.monotonic() - started) * 1000)
    return status, rows


def fastcheck(project: LocalProject, args: Arguments) -> Arguments:
    started = time.monotonic()
    guard = PathGuard(project.path)
    files, includes, overrides, top = _inputs(project, args, guard)
    binaries = {name: discover(name) for name in args.get("engines", ["slang", "verilator"])}
    available = [name for name, path in binaries.items() if path]
    with tempfile.TemporaryDirectory(prefix="ecc-fastcheck-") as tmp:
        root = Path(tmp) / "project"
        root.mkdir()
        if available:
            if not files:
                raise ToolError("No RTL files to check. Supply rtlFiles or overrides.")
            includes = _stage(guard, root, files, includes, overrides)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(_run, name, path, root, files, includes, top)
                for name, path in binaries.items()
            ]
            results = [job.result() for job in jobs]
    engines = [status for status, _ in results]
    rows = [row for _, diagnostics in results for row in diagnostics]
    result: Arguments = {
        "passed": all(e["passed"] for e in engines if e["available"]),
        "availableEngines": available,
        "fallbackUsed": not available,
        "engines": engines,
        "durationMs": round((time.monotonic() - started) * 1000),
        "errorCount": sum(d["severity"] == "error" for d in rows),
        "warningCount": sum(d["severity"] == "warning" for d in rows),
        "checkedFiles": [],
        "diagnostics": [],
    }
    budget = OutputBudgeter()
    for key, values in (("checkedFiles", list(map(str, files))), ("diagnostics", rows)):
        for value in values:
            result[key].append(value)
            if not budget.fits_wire_budget(json_text(result)):
                result[key].pop()
                break
    return result
