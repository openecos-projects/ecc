"""Signoff package collection: discovery, materialization, and archiving.

The collector core orchestrates one signoff package build: it verifies
step states, copies artifacts into ``final/reports`` layout, writes the
manifest and summary, and archives the tree. Package contents live in files.py, validation in
analysis.py, artifact lookup in discovery.py, and the package data
model in models.py.
"""

import json
import os
import shutil
import tarfile
import time
from pathlib import Path

from chipcompiler.data.artifacts.lef import delivery_kind
from chipcompiler.data.checklist import workspace_checklist_path
from chipcompiler.data.flow.policy import FlowInputStepError, is_skipped_record
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import (
    POST_HARDEN_GDS_STEPS,
    POST_HARDEN_STEPS,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
)
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.engine.signoff.analysis import CollectorAnalysisMixin
from chipcompiler.engine.signoff.discovery import CollectorDiscoveryMixin
from chipcompiler.engine.signoff.files import PackageFiles
from chipcompiler.engine.signoff.models import (
    SignoffPackageIssue,
    SignoffPackageOptions,
    SignoffPackageResult,
)
from chipcompiler.engine.signoff.summary import render_workspace_report as generate_text_report
from chipcompiler.utility.filelist import (
    FILELIST_SUFFIXES,
    parse_filelist,
    resolve_initial_rtl,
    rewrite_absolute_entries,
)


class SignoffPackageCollector(CollectorAnalysisMixin, CollectorDiscoveryMixin):
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def text_report(self) -> str:
        """GUI-parity text design summary for this workspace."""
        return generate_text_report(self.workspace)

    def collect(
        self,
        options: SignoffPackageOptions | None = None,
    ) -> SignoffPackageResult:
        options = options or SignoffPackageOptions()
        if self.workspace is None or not self.workspace.directory:
            raise FileNotFoundError("workspace is not configured")

        workspace_dir = Path(self.workspace.directory)
        if not workspace_dir.exists():
            raise FileNotFoundError(f"workspace does not exist: {workspace_dir}")

        refresh_issues = (
            self._refresh_workspace_analysis(workspace_dir) if options.refresh_analysis else []
        )

        from chipcompiler.data.workspace.config import workspace_config_path

        parameters = self._read_parameters(workspace_config_path(workspace_dir))
        design = (
            self.workspace.design.name
            or parameters.get("design", "")
            or self._design_from_outputs(workspace_dir)
        )
        top_module = self.workspace.design.top_module or parameters.get("top_module", "") or design
        pdk_name = getattr(self.workspace.pdk, "name", "") or parameters.get("pdk", "")
        if not design:
            raise ValueError("cannot determine design name for signoff package")

        package_root = Path(options.output_dir) if options.output_dir else workspace_dir / "signoff"
        package_dir = package_root / f"{design}_signoff_package"
        if options.materialize:
            if package_dir.exists():
                shutil.rmtree(package_dir)
            package_dir.mkdir(parents=True, exist_ok=True)

        files = PackageFiles(workspace_dir, package_dir, options.materialize)
        warnings: list[str] = []

        from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage, resolve_step_dir

        flow_path = workspace_dir / "home" / "flow.json"
        checklist_path = workspace_checklist_path(workspace_dir)
        if self.workspace.flow.path is None:
            self.workspace.flow.path = flow_path
        lineage = resolve_signoff_lineage(self.workspace, resolve_lineage=options.resolve_lineage)

        flow_steps = self.workspace.flow.steps()
        local_steps = {str(step.get("name", "")) for step in flow_steps if step.get("name")}
        succeeded_steps = {
            str(step.get("name", ""))
            for step in flow_steps
            if step.get("state") == StateEnum.Success.value
        }
        directories = self._directories()

        def step_source(step_name: str) -> tuple[Path, str | None, bool]:
            return resolve_step_dir(
                workspace_dir, directories, lineage, step_name, local_steps=local_steps
            )

        has_local_synthesis = self.workspace.flow.has_step(StepEnum.SYNTHESIS)
        has_synthesis = has_local_synthesis or (lineage.resolved_synthesis_verilog is not None)
        synthesis_verilog = (
            self._synthesis_output_verilog()
            if has_local_synthesis
            else lineage.resolved_synthesis_verilog
        )
        synthesis_inherited = (
            not has_local_synthesis and lineage.resolved_synthesis_verilog is not None
        ) or (StepEnum.SYNTHESIS.value in lineage.inherited_steps)
        synthesis_ws_id = (
            lineage.resolved_synthesis_workspace_id
            if not has_local_synthesis
            else (
                str(
                    lineage.inherited_steps.get(StepEnum.SYNTHESIS.value, {}).get(
                        "source_workspace_id"
                    )
                    or ""
                )
                or lineage.source_workspace_id
                if synthesis_inherited
                else None
            )
        )
        # The gate netlist follows the flow policy's input chain. A workspace
        # whose ledger has no post_route_lec (skipped at creation) never requires
        # it, so the gate is only resolved when the step is in the ledger or
        # resolved from a verified ancestor workspace.
        post_route_lec = next(
            (
                step
                for step in flow_steps
                if step.get("name") == SkippableStepEnum.POST_ROUTE_LEC.value
            ),
            None,
        )
        resolved_lec = (
            lineage.resolved_steps.get(SkippableStepEnum.POST_ROUTE_LEC.value)
            if post_route_lec is None
            else None
        )
        post_route_lec_skipped = post_route_lec is not None and is_skipped_record(post_route_lec)
        lec_golden = lec_gate = None
        if post_route_lec is not None and not post_route_lec_skipped:
            # Both identities belong to the local execution chain, independently
            # of any ancestor synthesis deliverable included in the package.
            try:
                from chipcompiler.tools.ecc.lec_gates import post_route_lec_netlists

                lec_golden, lec_gate = post_route_lec_netlists(self.workspace)
            except (ImportError, OSError, TypeError, ValueError, FlowInputStepError) as error:
                files.issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="final/reports/post_route_lec/result.json",
                        location=SkippableStepEnum.POST_ROUTE_LEC.value,
                        reason=f"Could not resolve the post_route_lec gate netlist: {error}",
                        required=True,
                        destination="final/reports/post_route_lec/result.json",
                    )
                )
        # A ledger without post_route_lec, or one that deliberately skipped it,
        # never requires the proof regardless of inherited artifacts on disk.
        require_lec = (
            post_route_lec is not None
            and not post_route_lec_skipped
            and (
                post_route_lec.get("state") == StateEnum.Success.value
                or self._requires_post_route_lec(lec_golden, lec_gate)
            )
        ) or resolved_lec is not None
        required_steps = self._required_step_states(require_lec=require_lec, lineage=lineage)
        for step_name, state in required_steps.items():
            if state != StateEnum.Success.value:
                files.issues.append(
                    SignoffPackageIssue(
                        kind="flow",
                        label=f"{step_name} flow step",
                        location=step_name,
                        reason=f"State is {state or 'missing'}",
                        required=True,
                        destination=f"flow step {step_name}",
                    )
                )

        config_dir = workspace_dir / "config"
        files.collect_configs(config_dir)
        db_config = self._read_json(config_dir / "db_ecc.json")
        configured_filelist = (
            None
            if not has_local_synthesis
            else getattr(self.workspace.design, "input_filelist", None)
        )
        if lineage.resolved_origin_rtl is not None:
            origin_rtl: Path | None = lineage.resolved_origin_rtl
            origin_base_dir = lineage.resolved_origin_rtl.parent
            origin_ws_id = lineage.resolved_origin_workspace_id
            origin_inherited = True
        else:
            origin_rtl = resolve_initial_rtl(
                configured_filelist,
                getattr(self.workspace.design, "origin_verilog", None),
                workspace_dir / "origin",
            )
            origin_base_dir = workspace_dir / "origin"
            origin_inherited = lineage.package_scope == "continued_from_step"
            origin_ws_id = lineage.source_workspace_id if origin_inherited else None
        if origin_rtl is not None:
            rtl_suffix = ".v.gz" if origin_rtl.name.endswith(".v.gz") else origin_rtl.suffix.lower()
            rtl_destination = f"initial/{design}{rtl_suffix}"
        else:
            rtl_destination = f"initial/{design}.v"
        if origin_rtl is None or not origin_rtl.is_file():
            files.issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="Origin RTL",
                    location=files.review_source_path(origin_rtl, "origin"),
                    reason="Required file is missing or empty",
                    required=True,
                    destination=rtl_destination,
                )
            )
        origin_sdc = self._path_from_config(
            workspace_dir,
            db_config.get("INPUT", {}).get("sdc_path", ""),
        )
        if origin_sdc is None:
            origin_sdc, origin_sdc_reason = self._find_one(
                workspace_dir / "origin",
                preferred_name=f"{design}.sdc",
                pattern="*.sdc",
            )
            if origin_sdc is None:
                files.issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="Origin SDC",
                        location=f"origin/{design}.sdc",
                        reason=origin_sdc_reason,
                        required=True,
                        destination=f"initial/{design}.sdc",
                    )
                )

        harden_output = self._directories().path(StepEnum.HARDEN.value) / "output"
        files.add_file(
            role="harden.gds",
            source=harden_output / f"{design}_harden.gds",
            destination=f"harden/{design}.gds",
            required=True,
        )
        files.add_file(
            role="harden.lef",
            source=harden_output / f"{design}_harden.lef",
            destination=f"harden/{design}.lef",
            required=True,
        )
        files.add_file(
            role="harden.lib",
            source=harden_output / f"{design}_harden.lib",
            destination=f"harden/{design}.lib",
            required=True,
        )
        files.copy_tree_files(
            source_dir=harden_output / "timing_models",
            destination_dir="harden/timing_models",
            role="harden.timing_model",
        )
        files.add_file(
            role="harden.image",
            source=harden_output / f"{design}_harden.png",
            destination=f"harden/{design}.png",
        )

        if origin_rtl is not None and origin_rtl.is_file():
            # Like synthesis, a configured input_filelist is always a filelist;
            # runtime-created ones are suffixless (origin/filelist), so the
            # suffix check alone would miss them.
            is_filelist = (
                origin_rtl.suffix.lower() in FILELIST_SUFFIXES
                or origin_rtl.name == "filelist"
                or (configured_filelist is not None and origin_rtl == Path(configured_filelist))
            )
            if is_filelist:
                # Workspace creation copies filelist sources into origin/ keeping
                # each entry's filelist-relative path (absolute entries land at
                # their basename); bundle them the same way and rewrite absolute
                # entries to those basenames so the packaged filelist stays
                # resolvable. +incdir header trees are not bundled.
                try:
                    rtl_entries = parse_filelist(str(origin_rtl))
                    filelist_text = rewrite_absolute_entries(origin_rtl.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    # Without the entries the packaged filelist would dangle, so
                    # block the export instead of shipping an incomplete package.
                    files.issues.append(
                        SignoffPackageIssue(
                            kind="resource",
                            label="Origin RTL sources",
                            location=files.review_source_path(origin_rtl, "origin"),
                            reason=f"Could not parse origin filelist for packaging: {error}",
                            required=True,
                            destination=rtl_destination,
                        )
                    )
                    rtl_entries = []
                else:
                    files.add_file(
                        "initial.filelist",
                        origin_rtl,
                        rtl_destination,
                        required=True,
                        content=filelist_text,
                        source_workspace_id=origin_ws_id,
                        inherited=origin_inherited,
                    )
                packaged_entries = set()
                escaped_entries = []
                for rtl_entry in rtl_entries:
                    relative = (
                        os.path.basename(rtl_entry) if os.path.isabs(rtl_entry) else rtl_entry
                    )
                    # Parent-relative entries would escape initial/ (and already
                    # escaped origin/ at creation); bundling them corrupts the
                    # package layout, so they block the export instead.
                    normalized = os.path.normpath(relative)
                    if normalized == ".." or normalized.startswith(f"..{os.sep}"):
                        escaped_entries.append(rtl_entry)
                        continue
                    if normalized in packaged_entries:
                        continue
                    packaged_entries.add(normalized)
                    files.add_file(
                        "initial.verilog",
                        origin_base_dir / normalized,
                        f"initial/{normalized}",
                        required=True,
                        source_workspace_id=origin_ws_id,
                        inherited=origin_inherited,
                    )
                if escaped_entries:
                    files.issues.append(
                        SignoffPackageIssue(
                            kind="resource",
                            label="Origin RTL sources",
                            location=files.review_source_path(origin_rtl, "origin"),
                            reason=(
                                "Filelist entries escape the package layout: "
                                + ", ".join(escaped_entries)
                            ),
                            required=True,
                            destination=rtl_destination,
                        )
                    )
            else:
                files.add_file(
                    "initial.verilog",
                    origin_rtl,
                    rtl_destination,
                    required=True,
                    source_workspace_id=origin_ws_id,
                    inherited=origin_inherited,
                )
        if origin_sdc is not None:
            files.add_file("initial.sdc", origin_sdc, f"initial/{design}.sdc", required=True)
        parameters_config = workspace_config_path(workspace_dir)
        files.add_file(
            "initial.parameters",
            parameters_config,
            f"initial/{parameters_config.name}",
            required=True,
        )

        if has_synthesis:
            files.add_file(
                role="synthesis.verilog",
                source=synthesis_verilog,
                destination=f"synthesis/{design}.v.gz",
                required=True,
                source_workspace_id=synthesis_ws_id,
                inherited=synthesis_inherited,
            )

        if lec.required:
            lec_dir, lec_ws_id, lec_inherited = step_source(SkippableStepEnum.POST_ROUTE_LEC.value)
        lec_result = (
            lec_dir / "output" / f"{design}_{SkippableStepEnum.POST_ROUTE_LEC.value}_result.json"
        )
        if require_lec:
            files.add_file(
                role="lec.result",
                source=lec.result_json,
                destination="final/reports/post_route_lec/result.json",
                required=True,
                source_workspace_id=lec_ws_id,
                inherited=lec_inherited,
            )
            files.add_file(
                role="lec.equiv_status",
                source=lec_dir / "report" / "equiv_status.rpt",
                destination="final/reports/post_route_lec/report/equiv_status.rpt",
                required=True,
                source_workspace_id=lec_ws_id,
                inherited=lec_inherited,
            )
            files.add_file(
                role="lec.status_report",
                source=lec_dir / "report" / "run_lec_status.rpt",
                destination="final/reports/post_route_lec/report/run_lec_status.rpt",
                required=True,
                source_workspace_id=lec_ws_id,
                inherited=lec_inherited,
            )
            from chipcompiler.tools.lec_result import lec_result_status

            lec_status = lec_result_status(
                lec_result,
                golden_verilog=None if resolved_lec is not None else lec_golden,
                gate_verilog=None if resolved_lec is not None else lec_gate,
            )
            if lec_result.is_file() and lec_status != "proven":
                files.issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="lec.result",
                        location=files.review_source_path(
                            lec_result,
                            "final/reports/post_route_lec/result.json",
                        ),
                        reason=(
                            "LEC proof is stale; golden or gate netlist changed"
                            if lec_status == "stale"
                            else "LEC did not prove equivalence"
                        ),
                        required=True,
                        destination="final/reports/post_route_lec/result.json",
                    )
                )

        # The tapeout GDS: the last post-harden GDS step that ran, here or in
        # an ancestor workspace, else filler's.
        gds_source_step = next(
            (
                name
                for name in reversed(POST_HARDEN_GDS_STEPS)
                if name in lineage.resolved_steps or name in succeeded_steps
            ),
            StepEnum.FILLER.value,
        )
        files.collect_design(design, gds_source_step, step_source)
        sta_matrix = self._sta_matrix(self._read_json(config_dir / "sta_ecc.json"))
        files.collect_timing(top_module, sta_matrix, step_source)

        files.add_file("status.flow", flow_path, "final/reports/flow.json", required=True)

        report_step_names = list(self._step_dirs())
        for resolved_name in lineage.resolved_steps:
            if resolved_name not in report_step_names:
                report_step_names.append(resolved_name)
        for step_name in report_step_names:
            if step_name == SkippableStepEnum.POST_ROUTE_LEC.value:
                continue
            step_path, step_ws_id, step_inherited = step_source(step_name)
            kinds = (
                ("analysis", "report", "feature")
                if step_name in POST_HARDEN_STEPS
                else ("analysis", "report")
            )
            for kind in kinds:
                files.copy_tree_files(
                    source_dir=step_path / kind,
                    destination_dir=f"final/reports/{step_name}/{kind}",
                    role=f"report.{kind}",
                    source_workspace_id=step_ws_id,
                    inherited=step_inherited,
                )

        if options.include_debug:
            files.collect_debug_files()

        # Resource collection finds package evidence, but the refreshed home
        # checklist is the single authority for signoff readiness and export.
        from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist

        analysis_issues = refresh_issues
        checklist_data = rebuild_home_checklist(
            self.workspace,
            resource_issues=[*files.issues, *analysis_issues],
            persist=options.materialize,
            lineage=lineage,
        )
        files.add_file(
            "status.checklist",
            checklist_path,
            "final/reports/checklist.json",
            required=True,
        )
        checklist_counts = checklist_data.get("summary", {})
        checklist_items = checklist_data.get("checklist", [])
        blocked_items = [
            item
            for item in checklist_items
            if isinstance(item, dict) and item.get("blocked") is True
        ]
        attention_items = [
            item
            for item in checklist_items
            if isinstance(item, dict) and item.get("state") == "warning"
        ]
        missing_required = [str(item.get("id")) for item in blocked_items]
        missing_optional = [str(item.get("id")) for item in attention_items]
        if blocked_items or attention_items:
            warnings.append("home checklist requires attention; see final/reports/checklist.json")

        drc_dir, _drc_ws, _drc_inherited = step_source(StepEnum.DRC.value)
        qor_metrics = self._read_json(drc_dir / "analysis" / "qor_metrics.json")
        ok = len(blocked_items) == 0
        flow_success = all(state == StateEnum.Success.value for state in required_steps.values())
        provenance_summary = lineage.to_summary_dict()
        kind = delivery_kind(self.workspace.config.get("floorplan"))
        if kind == "chip_top_padring":
            warnings.append("Chip top pad ring LEF is reference only. Route IO through the pads.")
        summary = {
            "schema_version": 1,
            "status": "ok" if ok else "incomplete",
            "design": design,
            "top_module": top_module,
            "pdk": pdk_name,
            "provenance": provenance_summary,
            "required_steps": required_steps,
            "checks": {
                "flow": "passed" if flow_success else "failed",
                "home_checklist": checklist_counts,
                "qor_analysis_issue_count": len(analysis_issues),
            },
            "initial": {
                "verilog": rtl_destination,
                "sdc": f"initial/{design}.sdc",
                "parameters": f"initial/{parameters_config.name}",
            },
            "config": "config/",
            "harden": {
                "delivery_kind": kind,
                "gds": f"harden/{design}.gds",
                "lef": f"harden/{design}.lef",
                "lib": f"harden/{design}.lib",
            },
            "final": {
                "verilog": f"final/design/{design}.v.gz",
                "def": f"final/design/{design}.def.gz",
                "gds": f"final/design/{design}.gds",
                "image": f"final/design/{design}.png",
            },
            "qor_metrics": qor_metrics,
            "sta_matrix": sta_matrix,
            "missing_required": missing_required,
            "missing_optional": missing_optional,
            "warnings": warnings,
        }
        if lec.required:
            lec_payload = self._read_json(lec.result_json) if lec.result_json else {}
            lec_summary = {
                "status": lec.status,
                "result": "final/reports/post_route_lec/result.json",
                "golden_verilog": lec_payload.get("golden_verilog", ""),
                "gate_verilog": lec_payload.get("gate_verilog", ""),
            }
            lec_summary["equiv_status"] = "final/reports/post_route_lec/report/equiv_status.rpt"
            lec_summary["status_report"] = "final/reports/post_route_lec/report/run_lec_status.rpt"
            summary["lec"] = lec_summary
        if has_synthesis:
            summary["synthesis"] = {"verilog": f"synthesis/{design}.v.gz"}
        summary_path = package_dir / "summary.json"

        manifest = {
            "schema_version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "workspace": str(workspace_dir.resolve()),
            "design": design,
            "top_module": top_module,
            "pdk": pdk_name,
            "provenance": provenance_summary,
            "delivery_kind": kind,
            "gds_source_step": gds_source_step,
            "flow": {
                "source": "home/flow.json",
                "all_required_steps_success": flow_success,
            },
            "files": files.copied,
            "missing_required": missing_required,
            "missing_optional": missing_optional,
            "warnings": warnings,
        }
        manifest_path = package_dir / "manifest.json"

        archive_path = None
        if options.materialize:
            summary_path.write_text(json.dumps(summary, indent=2))
            manifest_path.write_text(json.dumps(manifest, indent=2))

            readme_path = package_dir / "README.md"
            input_verilog_description = "- Mapped synthesis netlist is under `synthesis/`.\n"
            if not has_synthesis:
                input_verilog_description = (
                    "- Original imported netlist is under `initial/` because this flow "
                    "has no Synthesis step.\n"
                )
            readme_path.write_text(
                f"# {design} Signoff Package\n\n"
                + f"- Workspace: {workspace_dir.resolve()}\n"
                + f"- Scope: {lineage.package_scope}\n"
                + f"- Status: {summary['status']}\n"
                + input_verilog_description
                + "- Harden outputs are under `harden/`.\n"
                + "- Final physical resources are under `final/`.\n"
                + "- Post-route LEC evidence is under `final/reports/post_route_lec/`.\n"
            )

            if options.archive and (ok or options.allow_incomplete):
                archive_path = str(package_dir.with_suffix(".tar.gz"))
                archive_file = Path(archive_path)
                if archive_file.exists():
                    archive_file.unlink()
                with tarfile.open(archive_file, "w:gz") as archive:
                    archive.add(package_dir, arcname=package_dir.name)

        return SignoffPackageResult(
            ok=ok,
            package_dir=str(package_dir),
            archive_path=archive_path,
            manifest_path=str(manifest_path),
            summary_path=str(summary_path),
            copied=files.copied,
            missing_required=missing_required,
            missing_optional=missing_optional,
            warnings=warnings,
            issues=files.issues,
        )

    def _step_dirs(self) -> dict[str, str]:
        """The directory of every step a signoff package reads, as recorded."""
        directories = self._directories()
        return {step: directories.name(step) for step in directories.reader_step_names()}

    def _directories(self) -> StepDirectories:
        flow = self.workspace.flow
        if flow.path is None:
            flow.path = Path(self.workspace.directory) / "home" / "flow.json"
        return StepDirectories.of(self.workspace)
