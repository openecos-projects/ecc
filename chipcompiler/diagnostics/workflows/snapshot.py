"""Compare the declared design inputs to files frozen under origin/."""

import hashlib
import io
import json
import shlex
from pathlib import Path

from chipcompiler.data.artifacts.identity import design_input_fingerprints, file_fingerprint
from chipcompiler.data.workspace.filelist_copy import prepare_filelist_freeze
from chipcompiler.data.workspace.sdc import is_generated_sdc
from chipcompiler.diagnostics.core.findings import Checks, finding
from chipcompiler.diagnostics.core.model import make_action
from chipcompiler.project.config import ProjectConfig
from chipcompiler.project.inputs import resolve_design_inputs
from chipcompiler.project.inputs.filelist import render_rtl_filelist
from chipcompiler.utility.filelist import FILELIST_SUFFIXES


def _declarations(cfg: ProjectConfig, workspace: Path) -> dict[str, str | None]:
    inputs = resolve_design_inputs(cfg)
    declared: dict[str, Path] = {}
    digests: dict[str, str | None] = {}
    if len(inputs.rtl) > 1 or (inputs.rtl and Path(inputs.rtl[0]).suffix in FILELIST_SUFFIXES):
        plan = None
        text = None
        filelist = inputs.rtl[0]
        if len(inputs.rtl) > 1:
            # Absolute entries and explicit destinations match the real temporary filelist.
            with io.StringIO() as stream:
                plan = render_rtl_filelist(cfg, workspace / "filelist", stream)
                text = stream.getvalue()
            filelist = str(plan.path)
        if plan or Path(filelist).is_file():
            freeze = prepare_filelist_freeze(
                filelist, str(workspace), filelist_plan=plan, rendered_input=text
            )
            digests[freeze.new_filelist.name] = hashlib.sha256(
                freeze.rendered_filelist.encode()
            ).hexdigest()
            for source, destination, _, _identity in (
                *freeze.planned_sources,
                *freeze.planned_incdir_files,
            ):
                declared[destination] = Path(source)
        else:
            declared[Path(filelist).name] = Path(filelist)
    elif inputs.rtl:
        path = Path(inputs.rtl[0])
        declared[path.name] = path
    for value in (inputs.netlist, inputs.def_, inputs.sdc, inputs.spef):
        if value:
            declared[Path(value).name] = Path(value)
    if inputs.golden_netlist:
        path = Path(inputs.golden_netlist)
        declared[f"golden_{path.name}"] = path
    digests.update({k: file_fingerprint(p) if p.is_file() else None for k, p in declared.items()})
    return digests


def check_snapshot(
    checks: Checks, cfg: ProjectConfig | None, project: Path, workspace: Path, name: str, step: str
) -> None:
    if cfg is None or not (workspace / "origin").is_dir():
        checks.add(
            "snapshot", "workspace.snapshot", "unverified", "Snapshot comparison unavailable."
        )
        return
    current = _declarations(cfg, workspace)
    frozen = {}
    for rel, digest in design_input_fingerprints(workspace, workspace).items():
        key = str(Path(rel).relative_to("origin"))
        path = workspace / rel
        if key.split("/")[0] in {"pre_CTS", "post_CTS"} or (
            path.name == "filelist" and key not in current
        ):
            continue
        if path.suffix == ".sdc" and is_generated_sdc(path):
            continue
        frozen[key] = digest
    # One RTL file freezes at origin/<basename>. A multi-file declaration
    # preserves project-relative paths and writes a generated filelist.
    multi = len(cfg.design_rtl) > 1
    if multi and "filelist" not in frozen:
        current.pop("filelist", None)
        for key in list(current):
            basename = Path(key).name
            if key != basename and basename in frozen and basename not in current:
                frozen[key] = frozen.pop(basename)
    elif not multi and (workspace / "origin/filelist").is_file():
        for value in resolve_design_inputs(cfg).rtl:
            path = Path(value)
            rel = str(path.relative_to(project)) if path.is_relative_to(project) else path.name
            if rel in frozen and path.name in current and rel != path.name:
                current[rel] = current.pop(path.name)
    added = sorted(current.keys() - frozen.keys())
    removed = sorted(frozen.keys() - current.keys())
    changed = []
    for key in sorted(current.keys() & frozen.keys()):
        if current[key] is None:
            removed.append(key)
        elif current[key] != frozen[key]:
            changed.append(key)
    if added or removed or changed:
        actions = [
            make_action(
                "refresh_workspace",
                "Refresh the workspace",
                cli_command=shlex.join(
                    ["ecc", "workspace", "refresh", name, "--project", str(project)]
                ),
            ),
            make_action(
                "create_new_workspace",
                "Create a new workspace",
                cli_command=f"ecc workspace create <new_ws> --project {shlex.quote(str(project))}",
            ),
        ]
        checks.report(
            "snapshot",
            finding(
                "workspace.snapshot_drifted",
                "Project design inputs differ from the frozen snapshot.",
                severity="warning",
                step=step,
                actions=actions,
                facts={
                    "changed_files": json.dumps(changed),
                    "added_files": json.dumps(added),
                    "removed_files": json.dumps(sorted(removed)),
                    "changed_count": len(changed),
                    "added_count": len(added),
                    "removed_count": len(removed),
                },
            ),
        )
    else:
        checks.add("snapshot", "workspace.snapshot", "pass", "Declared inputs match the snapshot.")
