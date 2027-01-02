#!/usr/bin/env python
import logging
import os
import re
import subprocess
import zlib
from pathlib import Path
from typing import TextIO

from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner, record_invocation
from chipcompiler.tools.yosys.artifacts import reset_netlists
from chipcompiler.tools.yosys.builder import is_clockless_synthesis
from chipcompiler.tools.yosys.checklist import YosysChecklist
from chipcompiler.tools.yosys.clock_ports import missing_clock_ports
from chipcompiler.tools.yosys.invocation import yosys_invocation
from chipcompiler.tools.yosys.metrics import build_step_metrics
from chipcompiler.tools.yosys.subflow import YosysSubFlow
from chipcompiler.tools.yosys.utility import (
    check_slang_support,
    check_yosys_version,
    get_yosys_runtime,
    yosys_temp_env,
)
from chipcompiler.utility.compressed_io import compress_file_atomic
from chipcompiler.utility.gzip import open_text_maybe_gzip
from chipcompiler.utility.path import require_path

logger = logging.getLogger(__name__)


def _finalize_gzip_netlist(netlist: str | Path | None) -> None:
    """Stream-compress a plain .gz.tmp netlist emitted by Yosys into its final .gz path."""
    if not netlist:
        return
    target = Path(netlist)
    if target.suffix != ".gz":
        return
    staged = Path(f"{target}.tmp")
    if staged.is_file():
        compress_file_atomic(staged, target, remove_source=True)


_SCAN_CHUNK_BYTES = 1 << 20
_FAST_STRIP_RE = re.compile(
    r'\\\S+|//[^\n]*|/\*[^*]*(?:\*(?!/)[^*]*)*\*/|"(?:\\(?:\r\n|[\s\S])|[^"\\\n])*"'
)
_FAST_CODE_RE = re.compile(r'//[^\n]*|/\*|"|\\\S*|(?<![\w$])(?:module|endmodule)(?![\w$])')
_PENDING_MOD_RE = re.compile(r'//[^\n]*|/\*|"|\\(\S*)|([\w$]+)')
_STRING_RE = re.compile(r'\\(?:\r\n|[\s\S])|["\n]')


def _iter_scan_chunks(stream):
    """Yield line-aligned chunks so tokens and escape sequences never split across chunks."""
    read = getattr(stream, "read", None)
    readline = getattr(stream, "readline", None)
    if callable(read) and callable(readline):
        while True:
            chunk = read(_SCAN_CHUNK_BYTES)
            if not chunk:
                break
            if not chunk.endswith("\n"):
                tail = readline()
                if tail:
                    chunk += tail
            yield chunk
        return
    batch: list[str] = []
    size = 0
    for line in stream:
        batch.append(line)
        size += len(line)
        if size >= _SCAN_CHUNK_BYTES and line.endswith("\n"):
            yield "".join(batch)
            batch.clear()
            size = 0
    if batch:
        yield "".join(batch)


def _scan_verilog_netlist(
    stream,
    *,
    top: str | None,
) -> tuple[bool, bool, bool, bool, str | None]:
    """Full-stream Verilog lexical scanner for netlist completeness verification (P1-14 / R6-14).

    Handles escaped identifiers (`\\foo.endmodule `, `\\foo.module `, `\\a//b `) BEFORE
    comment/string scanning, treats `[A-Za-z0-9_$]` as identifier characters (`foo$endmodule`),
    carries pending `module` declarations across newlines (`module\\ntop;`), tracks all open
    modules so truncated trailing modules (`module top; endmodule module another;`) fail, and
    validates terminal lexer state at EOF (rejecting unterminated `/*` block comments or `"`
    string literals).
    """
    saw_content = False
    matched_top = False
    in_any_module = False
    in_top_module = False
    top_closed = False
    pending_module_name = False
    in_block_comment = False
    in_string = False
    structural_error: str | None = None

    for buf in _iter_scan_chunks(stream):
        if saw_content and not (in_block_comment or in_string or pending_module_name):
            # Strip complete escaped identifiers, comments, and single-line strings in C.
            # If no unclosed /* or " and no "module" (which also covers "endmodule") remain,
            # this entire chunk has no state transitions.
            stripped = _FAST_STRIP_RE.sub(" ", buf)
            if "/*" not in stripped and '"' not in stripped and "module" not in stripped:
                continue
        pos = 0
        length = len(buf)
        while pos < length:
            if in_block_comment:
                end = buf.find("*/", pos)
                if end == -1:
                    pos = length
                else:
                    in_block_comment = False
                    pos = end + 2
                continue
            if in_string:
                match = _STRING_RE.search(buf, pos)
                if match is None:
                    pos = length
                    continue
                tok = match.group(0)
                pos = match.end()
                if tok == '"':
                    in_string = False
                elif tok == "\n":
                    structural_error = structural_error or "unterminated string literal"
                    in_string = False
                continue
            if pending_module_name:
                match = _PENDING_MOD_RE.search(buf, pos)
                if match is None:
                    pos = length
                    continue
                pos = match.end()
                tok = match.group(0)
                if tok.startswith("//"):
                    continue
                if tok == "/*":
                    in_block_comment = True
                    continue
                if tok == '"':
                    in_string = True
                    continue
                ident = match.group(1) if match.group(1) is not None else match.group(2)
                if not ident:
                    continue
                pending_module_name = False
                if structural_error is None and (not top or ident == top):
                    matched_top = True
                    in_top_module = True
                continue

            match = _FAST_CODE_RE.search(buf, pos)
            if match is None:
                if not saw_content and buf[pos:].strip():
                    saw_content = True
                pos = length
                continue
            if not saw_content and buf[pos : match.start()].strip():
                saw_content = True
            tok = match.group(0)
            pos = match.end()
            if tok.startswith("//"):
                continue
            if tok == "/*":
                in_block_comment = True
                continue
            if tok == '"':
                in_string = True
                saw_content = True
                continue
            if tok[0] == "\\":
                if len(tok) > 1:
                    saw_content = True
                continue
            saw_content = True
            if structural_error is not None:
                continue
            if tok == "module":
                if in_any_module:
                    structural_error = "unclosed module before next module declaration"
                else:
                    in_any_module = True
                    pending_module_name = True
            else:
                if not in_any_module:
                    structural_error = "unexpected endmodule without open module"
                else:
                    in_any_module = False
                    if in_top_module:
                        top_closed = True
                        in_top_module = False

    if in_block_comment:
        structural_error = structural_error or "unterminated block comment"
    if in_string:
        structural_error = structural_error or "unterminated string literal"
    if pending_module_name or in_any_module:
        structural_error = structural_error or "truncated module missing endmodule"
    return saw_content, matched_top, top_closed, in_any_module, structural_error


def _output_netlist_error(
    workspace: Workspace, netlist: str | Path, *, source_path: str | Path | None = None
) -> str | None:
    """Return an error if *netlist* is empty, unreadable, truncated, or lacks the top module."""
    top = workspace.design.top_module or workspace.design.name
    read_path = source_path if source_path is not None else netlist
    try:
        with open_text_maybe_gzip(read_path, errors="replace") as stream:
            saw_content, matched_top, top_closed, _in_any, structural_error = _scan_verilog_netlist(
                stream, top=top
            )
    except (OSError, EOFError, zlib.error) as exc:
        return f"output netlist {netlist} could not be read: {exc}"
    if not saw_content:
        return f"output netlist {netlist} is empty"
    if structural_error is not None:
        return f"output netlist {netlist} is truncated or malformed ({structural_error})"
    if not matched_top:
        if top:
            return f"output netlist {netlist} does not define top module {top!r}"
        return f"output netlist {netlist} does not define any module"
    if not top_closed:
        return f"output netlist {netlist} is truncated (top module {top!r} missing endmodule)"
    return None


def _run_ecc_synthesis_sta(workspace: Workspace, step: YosysStep, ecc_module=None) -> bool:
    """Run optional ECC STA without making ECC a Yosys import dependency."""
    try:
        from chipcompiler.data.flow.controls import (
            synthesis_output_sdf_requested,
            synthesis_power_requested,
        )
        from chipcompiler.tools.ecc.runner import run_sta_without_spef

        return run_sta_without_spef(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            output_sdf=synthesis_output_sdf_requested(),
            estimate_power=synthesis_power_requested(workspace),
        )
    except Exception as exc:
        workspace.logger.warning(
            "Post-synthesis STA is unavailable; synthesis result is kept: %s", exc
        )
        return False


def prepare_synthesis(
    step: YosysStep,
    yosys_cmd: list[str],
    cwd_dir: str,
    yosys_env: dict[str, str],
    log_file: TextIO,
) -> bool:
    """Validate the configured frontend and anchor Replay after the probes finish."""
    version_ok, _yosys_version, version_error = check_yosys_version(
        yosys_cmd=yosys_cmd,
        yosys_env=yosys_env,
    )
    if not version_ok:
        log_file.write(version_error + "\n")
        logger.error("%s", version_error)
        return False

    step_data = getattr(step, "data", None)
    if getattr(step_data, "requires_slang", True) and not check_slang_support(
        yosys_cmd=yosys_cmd,
        cwd_dir=cwd_dir,
        yosys_env=yosys_env,
        log_file=log_file,
    ):
        return False

    from chipcompiler.replay.capture import anchor_native_capture

    offset = anchor_native_capture()
    if offset is None:
        yosys_env.pop("ECC_REPLAY_OFFSET_NS", None)
    else:
        yosys_env["ECC_REPLAY_OFFSET_NS"] = offset
    log_file.flush()
    return True


def run_step(workspace: Workspace, step: YosysStep, ecc_module=None) -> bool:
    """
    Run the synthesis step using yosys.

    All configuration is provided via global_var.tcl (generated by builder.py).
    No environment variables are required.

    Args:
        workspace: The workspace containing design info
        step: The step workspace with paths and config
        ecc_module: Optional ECC instance used for the post-synthesis STA report

    Returns:
        True if synthesis succeeded, False otherwise
    """
    from chipcompiler.replay.log import open_step_log

    sub_flow = YosysSubFlow(workspace=workspace, workspace_step=step)
    log_path = step.log.file or ""

    yosys_cmd, runtime_env = get_yosys_runtime()
    if not yosys_cmd:
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
        error_msg = "Error: yosys is not available (bundled runtime or PATH)."
        try:
            with open_step_log(log_path) as log_file:
                log_file.write(error_msg + "\n")
        except Exception:
            pass
        logger.error(error_msg)
        return False

    input_verilog = step.input.verilog or ""
    input_filelist = workspace.design.input_filelist if workspace.design.input_filelist else ""

    # Validate that at least one of input_verilog or filelist is valid
    has_valid_verilog = input_verilog and os.path.exists(input_verilog)
    has_valid_filelist = input_filelist and os.path.exists(input_filelist)

    if not has_valid_verilog and not has_valid_filelist:
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
        logger.error("Neither RTL file (%s) nor filelist (%s) found", input_verilog, input_filelist)
        return False

    try:
        cwd_dir = str(step.script.dir or require_path(step.directory, "step directory"))

        cmd = yosys_cmd + ["yosys_synthesis.tcl"]

        with open_step_log(log_path) as log_file, yosys_temp_env(runtime_env) as yosys_env:
            if not prepare_synthesis(step, yosys_cmd, cwd_dir, yosys_env, log_file):
                sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
                return False
            reset_netlists(step)
            spec = yosys_invocation(cmd, Path(cwd_dir), yosys_env, "yosys_main")
            runner = ProcessManagedToolRunner(merge_stderr=True, stdout_fd=log_file.fileno())
            returncode = record_invocation(spec, runner.invoke(spec))

        if returncode != 0:
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
            logger.error(
                "yosys exited with non-zero status (%s); refusing to accept output netlists",
                returncode,
            )
            return False

        return finish_synthesis(workspace, step, sub_flow, ecc_module)

    except (subprocess.SubprocessError, OSError, ValueError) as e:
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Imcomplete)
        logger.error("Error running yosys: %s", e, exc_info=True)
        return False


def finish_synthesis(
    workspace: Workspace, step: YosysStep, sub_flow: YosysSubFlow, ecc_module=None
) -> bool:
    """Validate mapped outputs and publish synthesis analysis before the worker seals them."""
    from chipcompiler.replay.events import suspend_capture

    log_path = step.log.file or ""
    if not step.output.verilog:
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
        logger.error("Missing synthesis output netlist path")
        return False

    scanned_paths: set[Path] = set()
    for label, target_netlist in (
        ("main netlist", step.output.verilog),
        ("golden netlist", step.output.golden_verilog),
        ("simulation netlist", step.output.sim_verilog),
    ):
        if not target_netlist:
            continue
        target_path = Path(target_netlist)
        resolved = target_path.resolve()
        if resolved in scanned_paths:
            continue
        staged = Path(f"{target_path}.tmp") if target_path.suffix == ".gz" else None
        if staged is not None and staged.is_file():
            # Scan the staged plain netlist before compressing so we avoid
            # decompressing the full gzip stream back right after writing it.
            netlist_error = _output_netlist_error(workspace, target_netlist, source_path=staged)
            if not netlist_error:
                _finalize_gzip_netlist(target_netlist)
        else:
            _finalize_gzip_netlist(target_netlist)
            netlist_error = _output_netlist_error(workspace, target_netlist)
        if netlist_error:
            with open(log_path, "a") as log_file:
                log_file.write(f"ERROR ({label}): {netlist_error}\n")
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
            logger.error("%s (%s)", netlist_error, label)
            return False
        scanned_paths.add(resolved)

    clock_problems = missing_clock_ports(workspace, step.output.verilog)
    if clock_problems:
        with open(log_path, "a") as log_file:
            log_file.writelines(f"ERROR: {problem}\n" for problem in clock_problems)
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
        logger.error("; ".join(clock_problems))
        return False

    sub_flow.update_step(step_name="run yosys", state=StateEnum.Success)

    skip_reason = None
    if not workspace.parameters.data.get("run_analysis", True):
        skip_reason = "flow.run_analysis is disabled"
    elif is_clockless_synthesis(workspace):
        skip_reason = "the design has no clock"

    if skip_reason:
        from chipcompiler.tools.ecc.sta_artifacts import discard_synthesis_sta_outputs

        logger.info("Skipping synthesis STA for %s because %s", step.name, skip_reason)
        discard_synthesis_sta_outputs(step)
    else:
        with suspend_capture():
            _run_ecc_synthesis_sta(workspace=workspace, step=step, ecc_module=ecc_module)

    build_step_metrics(workspace=workspace, step=step)

    sub_flow.update_step(step_name="analysis", state=StateEnum.Success)

    YosysChecklist(workspace=workspace, workspace_step=step, init_checklist=False).check()
    return True
