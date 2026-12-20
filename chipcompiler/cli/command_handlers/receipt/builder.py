"""Build a portable receipt from the frozen inputs and committed workspace records."""

import re
import shlex
import subprocess
from contextlib import suppress
from pathlib import Path

from chipcompiler.analysis.diagnostics.evidence import step_status
from chipcompiler.analysis.diagnostics.parameters import core_utilization, read_toml
from chipcompiler.cli.core.version_info import ecc_version
from chipcompiler.cli.experiments.archive import payload_fingerprint
from chipcompiler.cli.experiments.operations import project_path
from chipcompiler.data.artifacts.identity import design_input_fingerprints
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.pdk import get_pdk
from chipcompiler.data.step_parameters import step_value
from chipcompiler.data.workspace.config import workspace_config_path
from chipcompiler.storage.ledger.results import apply_step_results
from chipcompiler.utility.json import JsonObject, finite_number

from .evidence import artifact, evidence_scope, identifier, qor_summary


def _git_commit(workspace: Path) -> str | None:
    with suppress(OSError, subprocess.SubprocessError):
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=workspace,
            capture_output=True,
            timeout=3,
            check=True,
        )
        commit = result.stdout.strip()
        if re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
            return commit.decode("ascii")
    return None


def _digest(workspace: Path, design: JsonObject, manifest: JsonObject) -> str | None:
    with suppress(OSError, ValueError):
        if frozen := design_input_fingerprints(workspace, workspace):
            return "sha256:" + payload_fingerprint(frozen)
    for source in (design, manifest):
        digest = source.get_str("source_digest") or source.get_str("sourceDigest")
        if re.fullmatch(r"(?:sha256:)?[A-Fa-f0-9]{64}", digest):
            return digest
    return None


def _pdk_version(workspace: Path, pdk: JsonObject) -> str | None:
    if version := identifier(pdk.get("version")):
        return version
    if config := pdk.get_str("config"):
        return identifier(artifact(workspace, config).get("version"))
    root = pdk.get_str("root")
    if root and Path(root).is_absolute() and Path(root).is_dir():
        with suppress(ValueError, OSError):
            return identifier(get_pdk(pdk.get_str("name"), root, validate=False).version)
    return None


def _parameters(design: JsonObject, params: JsonObject, flow: JsonObject) -> dict:
    frequency = design.get_number("frequency_mhz") or params.get_number("frequency_max")
    period = params.get_number("clock_period") or design.get_number("clock_period")
    if flow.get("no_clock") is True:
        period = frequency = None
    elif period is None and frequency and frequency > 0:
        period = finite_number(1000 / frequency)
    return {
        "floorplan.core_util": core_utilization(params),
        "clock_period": period,
        "frequency_mhz": frequency,
        "place.target_density": finite_number(
            step_value(params, "placement", "place.target_density", None)
        )
        or params.get_obj("place").get_number("target_density")
        or params.get_number("place.target_density")
        or params.get_number("target_density"),
    }


def _workspace_entry(project: Path, workspace: Path, manifest: JsonObject) -> JsonObject:
    for row in manifest.get_list("workspaces"):
        entry = JsonObject(row)
        path = entry.get_str("workspace_path") or entry.get_str("workspace_id")
        if path and (project / path).resolve() == workspace:
            return entry
    return JsonObject()


def build_receipt(workspace: Path) -> dict:
    project = project_path(str(workspace))
    manifest = JsonObject(artifact(project, "project.json"))
    entry = _workspace_entry(project, workspace, manifest)
    config = read_toml(project / "ecc.toml")
    snapshot = read_toml(workspace_config_path(workspace))
    ledger = artifact(workspace, "home/flow.json")
    steps = ledger.get("steps")
    if (
        not isinstance(steps, list)
        or not steps
        or any(not isinstance(step, dict) or not identifier(step.get("name")) for step in steps)
    ):
        raise ValueError("Expected a workspace with a valid home/flow.json step list.")
    apply_step_results(ledger, workspace, digest_field=STEP_RESULTS_DIGEST_FIELD)
    design = JsonObject({**config.get_obj("design"), **snapshot.get_obj("design")})
    pdk = JsonObject({**config.get_obj("pdk"), **snapshot.get_obj("pdk")})
    params = JsonObject({**config.get_obj("params"), **snapshot.get_obj("params")})
    flow = JsonObject({**config.get_obj("flow"), **snapshot.get_obj("flow")})
    policy = next(
        (source for source in (JsonObject(ledger), flow, entry) if "skip_steps" in source), entry
    )
    skips = [identifier(name) or "unknown" for name in policy.get_list("skip_steps")]
    workspace_id = identifier(entry.get("workspace_id") or workspace.name)
    if not workspace_id:
        raise ValueError("Cannot represent the workspace name as a portable ECC selector.")
    command = shlex.join(
        [
            "ecc",
            "run",
            "--project",
            ".",
            "--workspace",
            workspace_id,
            "--from",
            steps[0]["name"],
            "--to",
            steps[-1]["name"],
        ]
    )
    recorded_version = identifier(ledger.get("ecc_version"))
    return {
        "schemaVersion": "ecc-experiment-receipt-v1",
        "design": {
            "project": identifier(
                manifest.get("name") or manifest.get("design_name") or design.get("name")
            ),
            "name": identifier(design.get("name") or manifest.get("design_name")),
            "top": identifier(
                design.get("top") or manifest.get_obj("base_design").get("top_module")
            ),
            "sourceDigest": _digest(workspace, design, manifest),
            "gitCommit": _git_commit(workspace),
        },
        "toolchain": {
            "eccVersion": recorded_version or identifier(ecc_version()),
            "eccVersionSource": "ledger" if recorded_version else "receipt runtime",
            "pdkId": identifier(
                pdk.get("name") or pdk.get("id") or manifest.get_obj("base_design").get("pdk")
            ),
            "pdkVersion": _pdk_version(workspace, pdk),
            "profile": identifier(pdk.get("profile") or flow.get("profile") or flow.get("preset")),
        },
        "execution": {
            "completedSteps": sum(step_status(step) in ("success", "passed") for step in steps),
            "totalSteps": len(steps),
            "skip_steps": skips,
        },
        "evidenceScope": evidence_scope(workspace, steps, skips),
        "parameters": _parameters(design, params, flow),
        "qor": qor_summary(workspace, steps),
        "reproduceCommand": command,
    }
