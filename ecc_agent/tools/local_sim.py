"""Compile RTL and store each local simulation's artifacts in its own directory."""

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard, read_object

from .local_files import walk_files, write_atomic
from .source_text import RTL_SUFFIXES, source_path
from .vcd import inspect_vcd

_RUNS = ".ecc-agent-sim"
_LOG_LIMIT = 4096


def _run_dir(guard: PathGuard, sim_id: str) -> Path:
    return guard.resolve_unlinked(Path(_RUNS) / PathGuard.workspace_id(sim_id))


def _metadata(guard: PathGuard, run: Path) -> Arguments:
    return read_object(guard.resolve_unlinked(run / "meta.json"))


def _runs(guard: PathGuard) -> list[Arguments]:
    root = guard.resolve_unlinked(_RUNS)
    if not root.exists():
        return []
    rows = []
    for directory in root.iterdir():
        if not directory.is_symlink() and directory.is_dir():
            meta = guard.resolve_unlinked(directory / "meta.json")
            if meta.is_file():
                rows.append(read_object(meta))
    return sorted(rows, key=lambda row: (row.get("createdAt", 0), row["simId"]), reverse=True)


def _tail(stream, limit: int = _LOG_LIMIT) -> str:
    stream.seek(-min(stream.seek(0, 2), limit), 2)
    return stream.read().decode("utf-8", errors="replace")


def _sources(guard: PathGuard, args: Arguments) -> list[Path]:
    def resolve(value: str) -> Path:
        path = guard.resolve_unlinked(source_path(value))
        if path.suffix.lower() not in RTL_SUFFIXES or not path.is_file():
            raise ToolError(f"Expected an existing Verilog or SystemVerilog source: {value}")
        return path

    testbench = resolve(args["testbench"]) if "testbench" in args else None
    rtl = guard.resolve_unlinked("rtl")
    sources = (
        [resolve(value) for value in args["rtlFiles"]]
        if "rtlFiles" in args
        else [path for path in walk_files(guard, rtl) if path.suffix.lower() in RTL_SUFFIXES]
    )
    sources = [path for path in sources if path != testbench]
    if testbench:
        sources.append(testbench)
    if not sources:
        raise ToolError("No simulation sources. Supply rtlFiles or a testbench.")
    return sources


def _command(argv: list[str], run: Path, timeout: float) -> tuple[int | None, str, str]:
    with tempfile.TemporaryFile(dir=run) as stdout, tempfile.TemporaryFile(dir=run) as stderr:
        try:
            completed = subprocess.run(
                argv,
                cwd=run,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout,
                check=False,
            )
            code = completed.returncode
        except subprocess.TimeoutExpired:
            code = None
        return code, _tail(stdout), _tail(stderr)


def _diagnostics(output: str, status: str) -> list[Arguments]:
    rows = []
    for line in output.splitlines():
        level = re.search(r"\b(error|fatal|warning)\b", line, flags=re.IGNORECASE)
        if level:
            rows.append(
                {
                    "severity": "warning" if level[0].lower() == "warning" else "error",
                    "message": line[:400],
                }
            )
    if status != "passed" and not any(row["severity"] == "error" for row in rows):
        rows.insert(0, {"severity": "error", "message": f"Simulation ended with {status}"})
    return rows[:20]


def _simulate(guard: PathGuard, args: Arguments) -> Arguments:
    compiler, runtime = shutil.which("iverilog"), shutil.which("vvp")
    if not compiler or not runtime:
        raise ToolError("Local simulation requires iverilog and vvp on PATH")
    sources = _sources(guard, args)
    top = args.get("topModule")
    if top and top.startswith("-"):
        raise ToolError("Invalid topModule")
    limit = min(args.get("timeoutSec", 15), 30)
    sim_id = uuid4().hex
    run = _run_dir(guard, sim_id)
    run.mkdir(mode=0o700, parents=True)
    binary = guard.resolve_unlinked(run / "sim.vvp")
    argv = [compiler, "-g2012", "-o", str(binary)]
    if top:
        argv.extend(("-s", top))
    argv.extend(map(str, sources))
    started = time.monotonic()
    created = time.time_ns()
    code, stdout, stderr = _command(argv, run, limit)
    status = "timeout" if code is None else "compile_error" if code else "passed"
    if status == "passed":
        remaining = limit - (time.monotonic() - started)
        if remaining <= 0:
            status = "timeout"
        else:
            code, out, err = _command([runtime, str(binary)], run, remaining)
            stdout, stderr = (stdout + out)[-_LOG_LIMIT:], (stderr + err)[-_LOG_LIMIT:]
            status = "timeout" if code is None else "runtime_error" if code else "passed"
    wave = _save_waveform(guard, run)
    meta = {
        "simId": sim_id,
        "createdAt": created,
        "status": status,
        "runtimeMs": round((time.monotonic() - started) * 1000),
        "hasWaveform": wave is not None,
        "vcdPath": wave.relative_to(guard.allowed_root).as_posix() if wave else None,
        "diagnostics": _diagnostics(stdout + "\n" + stderr, status),
    }
    write_atomic(guard, run / "sim.log", stdout + "\n" + stderr)
    write_atomic(guard, run / "meta.json", json.dumps(meta))
    return {**meta, "stdout": stdout, "stderr": stderr}


def _save_waveform(guard: PathGuard, run: Path) -> Path | None:
    candidates = [
        path
        for path in walk_files(guard, run)
        if path.suffix.lower() == ".vcd" and path.stat().st_size
    ]
    if not candidates:
        return None
    waveform = guard.resolve_unlinked(run / "dump.vcd")
    if waveform not in candidates:
        candidates[0].replace(waveform)
    return waveform


def sim_run(guard: PathGuard, args: Arguments) -> Arguments:
    action = args.get("action", "run")
    if action == "list":
        return {"runs": _runs(guard)}
    if action == "detail":
        if not args.get("simId"):
            raise ToolError("simId is required for simulation detail")
        directory = _run_dir(guard, args["simId"])
        meta = _metadata(guard, directory)
        with guard.resolve_unlinked(directory / "sim.log").open("rb") as stream:
            return {**meta, "logTail": _tail(stream)}
    return _simulate(guard, args)


def waveform_inspect(guard: PathGuard, args: Arguments) -> Arguments:
    if "vcdPath" in args:
        path = guard.resolve_unlinked(args["vcdPath"])
    else:
        sim_id = args.get("simId")
        if sim_id is None:
            sim_id = next((row["simId"] for row in _runs(guard) if row.get("hasWaveform")), None)
        if sim_id is None:
            raise ToolError("No saved simulation waveform")
        path = guard.resolve_unlinked(_run_dir(guard, sim_id) / "dump.vcd")
    return inspect_vcd(path, path.relative_to(guard.allowed_root).as_posix(), args)
