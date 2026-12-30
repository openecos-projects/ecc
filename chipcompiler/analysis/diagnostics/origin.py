"""Preserve native substage and input evidence across the worker boundary."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chipcompiler.data.handshake.messages import StepRequest
    from chipcompiler.data.types import DesignData

from chipcompiler.diagnostics.core.model import (
    StepDiagnosticError,
    StructuredStepError,
    make_action,
)


def tool_error(
    code: str,
    stage: str,
    restart: str,
    message: str,
    facts: dict[str, object],
    *,
    kind: str = "input_error",
) -> StepDiagnosticError:
    action = make_action(
        code,
        f"Inspect {stage}",
        ui_target="chip_viewer.macro_placement" if restart == "macro_placement" else "step_config",
        cli_command=f"ecc run --only {restart}",
        rerun_from_step=restart,
    )
    return StepDiagnosticError(
        StructuredStepError(code, message, kind, stage, facts=facts, actions=[action])
    )


@contextmanager
def harden_export(stage: str, path: str) -> Iterator[None]:
    try:
        yield
    except StepDiagnosticError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        facts: dict[str, object] = {"output": path, "reason": "export_failed"}
        if isinstance(exc, FileNotFoundError):
            facts.update(reason="missing_input", path=exc.filename)
        raise tool_error(
            "harden.export_failed", stage, "harden", str(exc), facts, kind="tool_error"
        ) from exc


def missing_upstream(
    request: "StepRequest", missing: frozenset["DesignData"]
) -> StepDiagnosticError:
    """An accepted upstream link identifies a producer even if it published no output."""
    from chipcompiler.analysis.diagnostics.causes import missing_input_error
    from chipcompiler.data.step import STEP_DIRECTORIES, unindexed_step_directory
    from chipcompiler.data.types import DesignState

    names = ", ".join(sorted(missing))
    links = {
        request.design_source if isinstance(item, DesignState) else request.upstream.get(item)
        for item in missing
    }
    if len(links) == 1 and (link := links.pop()) is not None:
        directory = unindexed_step_directory(link.step_directory)
        producer = next(
            (name for name, dirname in STEP_DIRECTORIES.items() if dirname == directory), None
        )
        if producer:
            message = f"{producer} did not publish required {names} for {request.step}"
            code = (
                "sta.spef_missing"
                if request.step == "sta" and producer == "rcx"
                else "step.upstream_invalid"
            )
            return tool_error(
                code,
                "input_validation",
                producer,
                message,
                {
                    "missing_input": names,
                    "producer": producer,
                    "path": f"{link.step_directory}/rsp.json",
                    "artifact_status": "invalid",
                },
            )
    message = (
        f"{request.step} cannot run: missing {names} "
        "(no upstream step provides it and the project does not declare it)"
    )
    return StepDiagnosticError(missing_input_error(names, message))


def reported_tool_error(
    step: str, lines: list[str], *, message: str = ""
) -> StepDiagnosticError | None:
    """Promote a native failure identified in the exception or current attempt log."""
    from chipcompiler.analysis.diagnostics.causes import recognize_cause
    from chipcompiler.utility.tool_log import leveled_lines

    cause = recognize_cause(message, lines, list(leveled_lines(lines)), step_name=step)
    if cause is None:
        return None
    stages = {
        "post_floorplan.macro_location_mismatch": "macro_location",
        "post_floorplan.pdn_error": "pdn",
        "rcx.spef_or_tech_missing": "spef_publication",
    }
    stage = stages.get(cause.code)
    if not stage:
        return None
    return StepDiagnosticError(
        StructuredStepError(
            cause.code,
            str(cause.facts.get("evidence", cause.hint)),
            str(cause.kind),
            stage,
            hint=cause.hint,
            facts=cause.facts,
            actions=cause.actions,
        )
    )
