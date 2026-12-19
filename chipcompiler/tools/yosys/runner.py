#!/usr/bin/env python
import logging
import os
import re
import subprocess
import zlib
from pathlib import Path

from chipcompiler.data import StateEnum, Workspace, YosysStep
from chipcompiler.tools.yosys.builder import is_clockless_synthesis
from chipcompiler.tools.yosys.checklist import YosysChecklist
from chipcompiler.tools.yosys.clock_ports import missing_clock_ports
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


def _strip_verilog_comments(
    line: str,
    in_block_comment: bool,
    in_string: bool = False,
) -> tuple[str, bool, bool]:
    """Lexical single-line stripper for Verilog comments and string literal interiors (P1-14).

    Replaces string literal contents with empty quotes (`""`) and carries `in_string` across
    Verilog `\\`-continued multiline strings so `"abc\\\\\\nendmodule"` cannot spoof module closure.
    """
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if in_block_comment:
            end = line.find("*/", i)
            if end == -1:
                return "".join(out), True, False
            in_block_comment = False
            i = end + 2
            continue
        ch = line[i]
        if in_string:
            if ch == "\\":
                if i + 1 >= n:
                    return "".join(out), False, True
                nxt = line[i + 1]
                if nxt == "\n":
                    return "".join(out), False, True
                if nxt == "\r" and i + 2 < n and line[i + 2] == "\n":
                    return "".join(out), False, True
                i += 2
                continue
            if ch == '"':
                in_string = False
                out.append('"')
                i += 1
                continue
            if ch == "\n":
                in_string = False
                out.append("\n")
                i += 1
                continue
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append('"')
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = line[i + 1]
            if nxt == "/":
                break
            if nxt == "*":
                in_block_comment = True
                out.append(" ")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out), in_block_comment, in_string


def _output_netlist_error(workspace: Workspace, netlist: str | Path) -> str | None:
    """Return an error if *netlist* is empty, unreadable, truncated (missing endmodule), or lacks the top module (P1-14).

    Streams line-by-line with Verilog comment & multiline-string lexing and ordered keyword scanning
    so `module top; // endmodule`, `initial $display("abc\\\\\\nendmodule");`, and
    `module top;\\nmodule sub; endmodule` cannot spoof top-module closure.
    """
    top = workspace.design.top_module or workspace.design.name
    top_name_re = (
        re.compile(rf"^\s+\\?{re.escape(top)}(?:\s*[#(;]|\s*$)")
        if top
        else re.compile(r"^\s+\S+")
    )
    keyword_re = re.compile(r"(?<!\\)\b(module|endmodule)\b")
    saw_content = False
    matched_top = False
    in_top_module = False
    top_closed = False
    in_block_comment = False
    in_string = False
    try:
        with open_text_maybe_gzip(netlist, errors="replace") as stream:
            for raw_line in stream:
                line, in_block_comment, in_string = _strip_verilog_comments(
                    raw_line, in_block_comment, in_string
                )
                if line.strip():
                    saw_content = True
                for match in keyword_re.finditer(line):
                    kw = match.group(1)
                    if kw == "module":
                        if in_top_module:
                            # A new module began before closing top module -> top module is truncated/unclosed!
                            return f"output netlist {netlist} has unclosed top module {top!r}"
                        if top_name_re.match(line[match.end() :]):
                            matched_top = True
                            in_top_module = True
                    elif kw == "endmodule":
                        if in_top_module:
                            top_closed = True
                            in_top_module = False
    except (OSError, EOFError, zlib.error) as exc:
        return f"output netlist {netlist} could not be read: {exc}"
    if not saw_content:
        return f"output netlist {netlist} is empty"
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
        from chipcompiler.tools.ecc.runner import run_sta_without_spef

        return run_sta_without_spef(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
        )
    except Exception as exc:
        workspace.logger.warning(
            "Post-synthesis STA is unavailable; synthesis result is kept: %s", exc
        )
        return False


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
    from chipcompiler.replay.events import suspend_capture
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
            version_ok, _yosys_version, version_error = check_yosys_version(
                yosys_cmd=yosys_cmd,
                yosys_env=yosys_env,
            )
            if not version_ok:
                log_file.write(version_error + "\n")
                logger.error("%s", version_error)
                sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
                return False

            step_data = getattr(step, "data", None)
            if getattr(step_data, "requires_slang", True) and not check_slang_support(
                yosys_cmd=yosys_cmd,
                cwd_dir=cwd_dir,
                yosys_env=yosys_env,
                log_file=log_file,
            ):
                sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
                return False

            from chipcompiler.replay.capture import anchor_native_capture

            offset = anchor_native_capture()
            if offset is None:
                yosys_env.pop("ECC_REPLAY_OFFSET_NS", None)
            else:
                yosys_env["ECC_REPLAY_OFFSET_NS"] = offset
            # Remove any stale output artifacts before invoking Yosys so a clean exit
            # can never silently accept outputs left behind by an earlier attempt (P1-14).
            for stale_target in (step.output.verilog, step.output.sim_verilog, step.output.golden_verilog):
                if stale_target:
                    for p in (Path(stale_target), Path(f"{stale_target}.tmp")):
                        if p.is_file():
                            p.unlink()
            result = subprocess.run(
                cmd,
                cwd=cwd_dir,
                env=yosys_env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            from chipcompiler.tools.protocol import record_child_termination

            record_child_termination(
                {
                    "invocation_id": "yosys_main",
                    "tool_id": "yosys",
                    "raw_returncode": result.returncode,
                    "signal_number": (-result.returncode if result.returncode < 0 else None),
                }
            )

        if result.returncode != 0:
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
            logger.error(
                "yosys exited with non-zero status (%s); refusing to accept output netlists",
                result.returncode,
            )
            return False

        _finalize_gzip_netlist(step.output.verilog)
        _finalize_gzip_netlist(step.output.sim_verilog)
        _finalize_gzip_netlist(step.output.golden_verilog)

        golden_path = step.output.golden_verilog or ""
        sim_path = step.output.sim_verilog or ""
        golden_exists = not golden_path or os.path.exists(golden_path)
        sim_exists = not sim_path or os.path.exists(sim_path)
        if os.path.exists(step.output.verilog or "") and golden_exists and sim_exists:
            # P1-14: Verify structural integrity (top module + matching endmodule + full gzip stream) across ALL declared outputs!
            for label, target_netlist in (
                ("main netlist", step.output.verilog or ""),
                ("golden netlist", golden_path),
                ("simulation netlist", sim_path),
            ):
                if not target_netlist:
                    continue
                netlist_error = _output_netlist_error(workspace, target_netlist)
                if netlist_error:
                    with open(log_path, "a") as log_file:
                        log_file.write(f"ERROR ({label}): {netlist_error}\n")
                    sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
                    logger.error("%s (%s)", netlist_error, label)
                    return False

            clock_problems = missing_clock_ports(workspace, step.output.verilog or "")
            if clock_problems:
                with open(log_path, "a") as log_file:
                    log_file.writelines(f"ERROR: {problem}\n" for problem in clock_problems)
                sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
                logger.error("; ".join(clock_problems))
                return False

            sub_flow.update_step(step_name="run yosys", state=StateEnum.Success)

            with suspend_capture():
                if not workspace.parameters.data.get("run_analysis", True):
                    logger.info(
                        "Skipping synthesis STA for %s because flow.run_analysis is disabled",
                        step.name or "synthesis",
                    )
                elif is_clockless_synthesis(workspace):
                    logger.info(
                        "Skipping synthesis STA for %s because the design has no clock",
                        step.name or "synthesis",
                    )
                else:
                    _run_ecc_synthesis_sta(workspace=workspace, step=step, ecc_module=ecc_module)

            build_step_metrics(workspace=workspace, step=step)

            sub_flow.update_step(step_name="analysis", state=StateEnum.Success)

            checklist = YosysChecklist(workspace=workspace, workspace_step=step)
            checklist.check()

            return True
        else:
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)

            logger.error(
                "Output netlist not generated at %s or golden netlist not generated at %s. "
                "yosys exit code: %s",
                step.output.verilog,
                golden_path,
                result.returncode,
            )
            return False

    except (subprocess.SubprocessError, OSError, ValueError) as e:
        sub_flow.update_step(step_name="run yosys", state=StateEnum.Imcomplete)
        logger.error("Error running yosys: %s", e, exc_info=True)
        return False
