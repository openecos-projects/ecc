"""Human-readable guidance for stable CLI error codes."""

import shlex
from collections.abc import Mapping
from typing import NamedTuple


class Guidance(NamedTuple):
    hint: str
    next_cmd: str


_CATALOG = {
    "already_exists": Guidance(
        "Inspect the existing project or choose a new directory.", "ecc project show"
    ),
    "missing_config": Guidance("Select a project containing ecc.toml.", "ecc init --help"),
    "missing_manifest": Guidance(
        "Locate the project manifest or initialize a project.", "ecc init --help"
    ),
    "manifest_invalid": Guidance(
        "Correct the reported declaration in project.json.", "ecc project doctor{project}"
    ),
    "manifest_required": Guidance(
        "Run this command inside an ECC project or supply --project.", "ecc init --help"
    ),
    "workspace_required": Guidance(
        "Select a declared workspace with --workspace.", "ecc workspace list{project}"
    ),
    "workspace_not_declared": Guidance(
        "Check the workspace declarations in project.json.", "ecc workspace list{project}"
    ),
    "invalid_workspace": Guidance(
        "Check the selected workspace directory and flow ledger.", "ecc project doctor{project}"
    ),
    "workspace_id_conflict": Guidance(
        "Choose a unique workspace identifier.", "ecc workspace list{project}"
    ),
    "workspace_path_conflict": Guidance(
        "Choose a directory dedicated to this workspace.", "ecc workspace list{project}"
    ),
    "workspace_path_whitespace": Guidance(
        "Choose a workspace directory without whitespace.", "ecc workspace --help"
    ),
    "workspace_busy": Guidance(
        "Wait for the active workspace operation to finish.", "ecc status{project}{workspace}"
    ),
    "flow_range_requires_pair": Guidance(
        "Provide both ends of the requested step range.", "ecc run --help"
    ),
    "unknown_step": Guidance("Check the step names in the selected flow.", "ecc flow status"),
    "step_output_not_published": Guidance(
        "Inspect the producing step and its outputs.", "ecc log{step}{project}{workspace}"
    ),
    "step_input_missing": Guidance(
        "Check the declared inputs and the upstream step.", "ecc flow status"
    ),
    "env_not_ready": Guidance("Check the toolchain and PDK configuration.", "ecc doctor{project}"),
    "legacy_workspace_unsupported": Guidance(
        "Create a new project and workspace.", "ecc init --help"
    ),
}


def enrich_error_record(record: Mapping[str, object]) -> dict[str, object]:
    enriched = dict(record)
    guidance = _CATALOG.get(str(record.get("error")))
    if guidance:
        enriched.setdefault("hint", guidance.hint)

        def argument(flag: str, value: object) -> str:
            return f" {flag}{shlex.quote(value)}" if isinstance(value, str) and value else ""

        command = guidance.next_cmd.format(
            step=argument("", record.get("step")),
            project=argument("--project ", record.get("project")),
            workspace=argument(
                "--workspace ", record.get("workspace_id") or record.get("workspace")
            ),
        )
        enriched.setdefault("next_cmd", command)
    return enriched


def error_record(error: str, **fields: object) -> dict[str, object]:
    record: dict[str, object] = {"kind": "error", "error": error}
    record.update(fields)
    return record


def warning_record(warning: str, **fields: object) -> dict[str, object]:
    record: dict[str, object] = {"kind": "warning", "warning": warning}
    record.update(fields)
    return record
