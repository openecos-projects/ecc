"""The blocks that terminal progress prints for a failed step.

* :func:`format_failure`: why the step failed, from its ledger failure record
  (``chipcompiler.data.step.failure``): the reason, the evidence lines and the hint;
* :func:`format_error_context`: the step-log lines around the error, for
  ``ecc run -v`` and for a step without a failure record.
"""

from chipcompiler.cli.inspection.log_view import _KIND_COLOR, _KIND_LABEL, LineKind
from chipcompiler.cli.rendering.pretty import CYAN, RED, RESET, style

_KIND_LABEL_COMPACT = {k: v.upper() for k, v in _KIND_LABEL.items()}


def format_error_context(log_path, context_lines, log_cmd, *, color=True):
    """Format a failure context block for interactive progress output.

    Args:
        log_path: Relative path to the failed step's log file.
        context_lines: List of LogLine objects from extract_error_context().
        log_cmd: Full disclosure command (e.g. 'ecc log synth --project p').
        color: Whether to emit ANSI color codes.
    """
    lines = []
    lines.append(f"error: {log_path}")

    if context_lines:
        max_no = max(ll.line_no for ll in context_lines)
        width = max(len(str(max_no)), 4)
    else:
        width = 4

    for ll in context_lines:
        no = str(ll.line_no).rjust(width)
        label = _KIND_LABEL_COMPACT[ll.kind]

        if color and ll.kind in _KIND_COLOR:
            code = _KIND_COLOR[ll.kind]
            if ll.kind == LineKind.ERROR:
                lines.append(f"  {no} {code}{label} {ll.text}{RESET}")
            else:
                lines.append(f"  {no} {code}{label}{RESET} {ll.text}")
        else:
            lines.append(f"  {no} {label} {ll.text}")

    lines.append(f"For more log info: {log_cmd}")
    lines.append(f'command="{log_cmd}"')
    return "\n".join(lines) + "\n"


_EVIDENCE_KIND = {
    "error": LineKind.ERROR,
    "crash": LineKind.ERROR,
    "warning": LineKind.WARNING,
    "context": LineKind.PLAIN,
}


def format_failure(failure, *, color=True):
    """Why a step failed, from its ledger failure record: the reason and the log lines."""
    kind = failure.get("kind", "")
    reason = style("reason:", RED, enabled=color)
    lines = [f"  {reason} {failure.get('summary', '')} ({kind})"]
    evidence = [entry for entry in failure.get("evidence") or [] if isinstance(entry, dict)]
    width = max((len(str(entry.get("line", ""))) for entry in evidence), default=0)
    for entry in evidence:
        line_kind = _EVIDENCE_KIND.get(str(entry.get("level")), LineKind.PLAIN)
        label = _KIND_LABEL_COMPACT[line_kind]
        if color and line_kind in _KIND_COLOR:
            label = f"{_KIND_COLOR[line_kind]}{label}{RESET}"
        lines.append(
            f"    {str(entry.get('line', '')).rjust(width)} {label} {entry.get('text', '')}"
        )
    if failure.get("hint"):
        hint = style("hint:", CYAN, enabled=color)
        lines.append(f"  {hint} {failure['hint']} ({failure.get('code')})")
    return "\n".join(lines) + "\n"
