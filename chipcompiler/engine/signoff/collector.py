"""Signoff package collection: discovery, materialization, and archiving.

The collector core orchestrates one signoff package build: it verifies
step states, copies artifacts into ``final/reports`` layout, writes the
manifest and summary, and archives the tree. Validation lives in
analysis.py, artifact lookup in discovery.py, and the package data
model in models.py.
"""

import glob
import json
import os
import shutil
import tarfile
import time
from pathlib import Path

from chipcompiler.data import (
    POST_HARDEN_STEPS,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.flow.policy import FlowInputStepError, is_skipped_record
from chipcompiler.data.step import StepDirectories
from chipcompiler.engine.signoff.analysis import CollectorAnalysisMixin
from chipcompiler.engine.signoff.discovery import CollectorDiscoveryMixin
from chipcompiler.engine.signoff.final_gds import FinalGdsVerdict, evaluate_final_gds
from chipcompiler.engine.signoff.freshness import SignoffFreshnessVerdict
from chipcompiler.engine.signoff.lineage import (
    SignoffLineageContext,
    resolve_signoff_lineage,
    resolve_step_dir,
)
from chipcompiler.engine.signoff.models import (
    SignoffPackageIssue,
    SignoffPackageOptions,
    SignoffPackageResult,
)
from chipcompiler.engine.signoff.qor_truth import SignoffQorTruth, evaluate_signoff_qor
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES, read_workspace_artifact
from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME
from chipcompiler.tools.ecc.power_artifacts import power_report_source_path
from chipcompiler.tools.ecc.sta_qor import (
    STA_CONFIG_PATH,
    STA_POWER_REPORT_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
    sta_artifact_directory,
)
from chipcompiler.utility import file_digest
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
        """GUI-parity text design summary for this workspace.

        The implementation lives in engine.signoff.report to keep this module
        from growing further; re-exported below as the public entry point.
        """
        return generate_text_report(self.workspace)

    def collect(
        self,
        options: SignoffPackageOptions | None = None,
        *,
        lineage: SignoffLineageContext | None = None,
        final_gds: FinalGdsVerdict | None = None,
        freshness: SignoffFreshnessVerdict | None = None,
        qor_truth: SignoffQorTruth | None = None,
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

        copied: list[dict] = []
        missing_required: list[str] = []
        missing_optional: list[str] = []
        warnings: list[str] = []
        issues: list[SignoffPackageIssue] = []

        def add_file(
            role: str,
            source: Path | None,
            destination: str,
            *,
            required: bool = False,
            content: str | None = None,
            source_workspace_id: str | None = None,
            inherited: bool = False,
            sha256: str | None = None,
        ) -> None:
            self._add_file(
                workspace_dir=workspace_dir,
                package_dir=package_dir,
                role=role,
                source=source,
                destination=destination,
                required=required,
                copied=copied,
                missing_required=missing_required,
                missing_optional=missing_optional,
                issues=issues,
                materialize=options.materialize,
                content=content,
                source_workspace_id=source_workspace_id,
                inherited=inherited,
                sha256=sha256,
            )

        flow_path = workspace_dir / "home" / "flow.json"
        if self.workspace.flow.path is None and not self.workspace.flow.data:
            self.workspace.flow.path = flow_path
        lineage = lineage or resolve_signoff_lineage(
            self.workspace, resolve_lineage=options.resolve_lineage
        )
        flow_steps = self.workspace.flow.steps()
        directories = StepDirectories.from_records(workspace_dir, flow_steps)
        qor_truth = qor_truth or evaluate_signoff_qor(self.workspace, lineage=lineage)

        def step_source(step_name: str) -> tuple[Path | None, str | None, bool]:
            return resolve_step_dir(directories, lineage, step_name)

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
        filler_dir, filler_ws_id, filler_inherited = step_source(StepEnum.FILLER.value)
        filler_output = filler_dir / "output" if filler_dir else None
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
                issues.append(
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
                missing_required.append(f"flow step {step_name} is {state or 'missing'}")
                issues.append(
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
        required_configs = {
            "db_ecc.json",
            "rcx_ecc.json",
            Path(STA_CONFIG_PATH).name,
        }
        if qor_truth.matrix.error:
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="STA configuration",
                    location=STA_CONFIG_PATH,
                    reason=qor_truth.matrix.error,
                    required=True,
                    destination=STA_CONFIG_PATH,
                )
            )
        if not config_dir.is_dir():
            missing_required.append("config directory")
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="Config directory",
                    location="config",
                    reason="Required directory does not exist",
                    required=True,
                    destination="config directory",
                )
            )
        else:
            for config_file in sorted(path for path in config_dir.rglob("*") if path.is_file()):
                rel = config_file.relative_to(config_dir).as_posix()
                if f"config/{rel}" == STA_CONFIG_PATH and qor_truth.matrix.error:
                    continue
                add_file(
                    role=f"config.{config_file.stem}",
                    source=config_file,
                    destination=f"config/{rel}",
                    required=config_file.name in required_configs,
                )
            for config_name in sorted(required_configs):
                if not (config_dir / config_name).is_file():
                    missing_required.append(f"config/{config_name}")
                    issues.append(
                        SignoffPackageIssue(
                            kind="resource",
                            label=f"Config {config_name}",
                            location=f"config/{config_name}",
                            reason="Required file is missing or empty",
                            required=True,
                            destination=f"config/{config_name}",
                        )
                    )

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
            missing_required.append("origin RTL")
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="Origin RTL",
                    location=self._review_source_path(workspace_dir, origin_rtl, "origin"),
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
                missing_required.append("origin SDC")
                issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="Origin SDC",
                        location=f"origin/{design}.sdc",
                        reason=origin_sdc_reason,
                        required=True,
                        destination=f"initial/{design}.sdc",
                    )
                )

        harden_dir, _, _ = step_source(StepEnum.HARDEN.value)
        harden_output = harden_dir / "output" if harden_dir else None
        for extension in ("gds", "lef", "lib"):
            filename = f"{design}_harden.{extension}"
            if harden_output is None:
                # Report the expected location without trusting an unrecorded directory.
                issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label=f"harden.{extension}",
                        location=f"{directories.name(StepEnum.HARDEN.value)}/output/{filename}",
                        reason="Required file is missing or empty",
                        required=True,
                        destination=f"harden/{design}.{extension}",
                    )
                )
                continue
            add_file(
                role=f"harden.{extension}",
                source=harden_output / filename,
                destination=f"harden/{design}.{extension}",
                required=True,
            )
        self._copy_tree_files(
            workspace_dir=workspace_dir,
            package_dir=package_dir,
            source_dir=harden_output / "timing_models" if harden_output else None,
            destination_dir="harden/timing_models",
            role="harden.timing_model",
            copied=copied,
            missing_optional=missing_optional,
            issues=issues,
            materialize=options.materialize,
        )
        add_file(
            role="harden.image",
            source=harden_output / f"{design}_harden.png" if harden_output else None,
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
                    issues.append(
                        SignoffPackageIssue(
                            kind="resource",
                            label="Origin RTL sources",
                            location=self._review_source_path(workspace_dir, origin_rtl, "origin"),
                            reason=f"Could not parse origin filelist for packaging: {error}",
                            required=True,
                            destination=rtl_destination,
                        )
                    )
                    rtl_entries = []
                else:
                    add_file(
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
                    add_file(
                        "initial.verilog",
                        origin_base_dir / normalized,
                        f"initial/{normalized}",
                        required=True,
                        source_workspace_id=origin_ws_id,
                        inherited=origin_inherited,
                    )
                if escaped_entries:
                    issues.append(
                        SignoffPackageIssue(
                            kind="resource",
                            label="Origin RTL sources",
                            location=self._review_source_path(workspace_dir, origin_rtl, "origin"),
                            reason=(
                                "Filelist entries escape the package layout: "
                                + ", ".join(escaped_entries)
                            ),
                            required=True,
                            destination=rtl_destination,
                        )
                    )
            else:
                add_file(
                    "initial.verilog",
                    origin_rtl,
                    rtl_destination,
                    required=True,
                    source_workspace_id=origin_ws_id,
                    inherited=origin_inherited,
                )
        if origin_sdc is not None:
            add_file("initial.sdc", origin_sdc, f"initial/{design}.sdc", required=True)
        parameters_config = workspace_config_path(workspace_dir)
        add_file(
            "initial.parameters",
            parameters_config,
            f"initial/{parameters_config.name}",
            required=True,
        )

        if has_synthesis:
            add_file(
                role="synthesis.verilog",
                source=synthesis_verilog,
                destination=f"synthesis/{design}.v.gz",
                required=True,
                source_workspace_id=synthesis_ws_id,
                inherited=synthesis_inherited,
            )

        lec_result: Path | None = None
        if require_lec:
            lec_name = SkippableStepEnum.POST_ROUTE_LEC.value
            lec_dir, lec_ws_id, lec_inherited = step_source(lec_name)
            assert lec_dir is not None
            lec_result = lec_dir / "output" / f"{design}_{lec_name}_result.json"
            add_file(
                role="lec.result",
                source=lec_result,
                destination="final/reports/post_route_lec/result.json",
                required=True,
                source_workspace_id=lec_ws_id,
                inherited=lec_inherited,
            )
            add_file(
                role="lec.equiv_status",
                source=lec_dir / "report" / "equiv_status.rpt",
                destination="final/reports/post_route_lec/report/equiv_status.rpt",
                required=True,
                source_workspace_id=lec_ws_id,
                inherited=lec_inherited,
            )
            add_file(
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
                missing_required.append("final/reports/post_route_lec/result.json")
                issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="lec.result",
                        location=self._review_source_path(
                            workspace_dir,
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

        add_file(
            role="final.design.verilog",
            source=filler_output / f"{design}_filler.v.gz" if filler_output else None,
            destination=f"final/design/{design}.v.gz",
            required=True,
            source_workspace_id=filler_ws_id,
            inherited=filler_inherited,
        )
        add_file(
            role="final.design.def",
            source=filler_output / f"{design}_filler.def.gz" if filler_output else None,
            destination=f"final/design/{design}.def.gz",
            required=True,
            source_workspace_id=filler_ws_id,
            inherited=filler_inherited,
        )
        final_gds = final_gds or evaluate_final_gds(
            workspace_dir,
            flow_steps=flow_steps,
            design=design,
            lineage=lineage,
            step_directories=directories,
        )
        gds_destination = f"final/design/{design}.gds"
        if final_gds.status == "available":
            add_file(
                role="final.design.gds",
                source=final_gds.path,
                destination=gds_destination,
                required=True,
                source_workspace_id=final_gds.source_workspace_id,
                inherited=final_gds.inherited,
                sha256=final_gds.sha256,
            )
        else:
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="final.design.gds",
                    location=final_gds.display_path,
                    reason=final_gds.summary,
                    required=True,
                    destination=gds_destination,
                )
            )
        add_file(
            role="final.design.image",
            source=filler_output / f"{design}_filler.png" if filler_output else None,
            destination=f"final/design/{design}.png",
            source_workspace_id=filler_ws_id,
            inherited=filler_inherited,
        )

        sta_dir, sta_ws_id, sta_inherited = step_source(StepEnum.STA.value)
        sta_matrix = [row.copy() for row in qor_truth.matrix.rows]
        expected_spefs: set[str] = set()
        for item in sta_matrix:
            expected_spefs.add(
                f"{top_module}_{item['rcx_corner']}_{self._temperature_token(item['temperature'])}C.spef"
            )
            if sta_dir is None:
                continue
            report_dir = sta_artifact_directory(
                sta_dir / "report",
                item["lib_corner"],
                item["temperature"],
                item["rcx_corner"],
            )
            feature_dir = sta_artifact_directory(
                sta_dir / "feature",
                item["lib_corner"],
                item["temperature"],
                item["rcx_corner"],
            )
            if report_dir is None or feature_dir is None:
                continue
            report_dest = (
                f"final/timing/sta/{item['lib_corner']}_"
                f"{self._temperature_token(item['temperature'])}/"
                f"{item['rcx_corner']}/report"
            )
            for report_name in STA_REPORT_FILENAMES:
                add_file(
                    role="final.sta_report",
                    source=report_dir / report_name,
                    destination=f"{report_dest}/{report_name}",
                    required=True,
                    source_workspace_id=sta_ws_id,
                    inherited=sta_inherited,
                )
            sdf_files = sorted(report_dir.glob("*.sdf.gz")) or sorted(report_dir.glob("*.sdf"))
            for sdf in sdf_files:
                item["sdf"] = f"{report_dest}/{sdf.name}"
                add_file(
                    role="final.sdf",
                    source=sdf,
                    destination=item["sdf"],
                    required=True,
                    source_workspace_id=sta_ws_id,
                    inherited=sta_inherited,
                )
            item["report"] = f"{report_dest}/qor_summary.rpt"
            feature_dest = report_dest.removesuffix("/report") + "/feature"
            add_file(
                role="final.sta_qor_summary",
                source=feature_dir / STA_QOR_SUMMARY_FILENAME,
                destination=f"{feature_dest}/{STA_QOR_SUMMARY_FILENAME}",
                required=True,
                source_workspace_id=sta_ws_id,
                inherited=sta_inherited,
            )
            add_file(
                role="final.sta_timing_paths",
                source=feature_dir / STA_TIMING_PATHS_FILENAME,
                destination=f"{feature_dest}/{STA_TIMING_PATHS_FILENAME}",
                required=True,
                source_workspace_id=sta_ws_id,
                inherited=sta_inherited,
            )
            item["qor_summary"] = f"{feature_dest}/{STA_QOR_SUMMARY_FILENAME}"
            item["timing_paths"] = f"{feature_dest}/{STA_TIMING_PATHS_FILENAME}"

        power_dir, power_ws_id, power_inherited = step_source(StepEnum.POWER_ANALYSIS.value)
        add_file(
            role="final.power_report",
            source=power_report_source_path(power_dir) if power_dir else None,
            destination="final/timing/power/power.rpt",
            source_workspace_id=power_ws_id,
            inherited=power_inherited,
        )
        for item in sta_matrix:
            if power_dir is None:
                break
            power_corner_dir = sta_artifact_directory(
                power_dir / "report",
                item["lib_corner"],
                item["temperature"],
                item["rcx_corner"],
            )
            if power_corner_dir is None:
                continue
            corner_report = power_corner_dir / STA_POWER_REPORT_FILENAME
            if corner_report.is_file():
                add_file(
                    role="final.power_corner_report",
                    source=corner_report,
                    destination=(
                        f"final/timing/power/{item['lib_corner']}_"
                        f"{self._temperature_token(item['temperature'])}/"
                        f"{item['rcx_corner']}/{STA_POWER_REPORT_FILENAME}"
                    ),
                    source_workspace_id=power_ws_id,
                    inherited=power_inherited,
                )

        rcx_dir, rcx_ws_id, rcx_inherited = step_source(StepEnum.RCX.value)
        rcx_output_dir = rcx_dir / "output" if rcx_dir else None
        from chipcompiler.tools.ecc.spef_io import published_spefs

        try:
            spef_paths = published_spefs(rcx_output_dir) if rcx_output_dir else []
        except (OSError, ValueError):
            # Ambiguous publications cannot fall back to expected filenames or a saved checklist.
            spef_paths = []
            rcx_output_dir = None
        published_names = {path.name.removesuffix(".gz"): path.name for path in spef_paths}
        expected_spefs = {published_names.get(name, name) for name in expected_spefs}
        if expected_spefs and rcx_output_dir:
            for spef_name in sorted(expected_spefs):
                add_file(
                    role="final.spef",
                    source=rcx_output_dir / spef_name,
                    destination=f"final/timing/spef/{spef_name}",
                    required=True,
                    source_workspace_id=rcx_ws_id,
                    inherited=rcx_inherited,
                )
            for spef_path in spef_paths:
                if spef_path.name not in expected_spefs:
                    add_file(
                        role="final.spef",
                        source=spef_path,
                        destination=f"final/timing/spef/{spef_path.name}",
                        source_workspace_id=rcx_ws_id,
                        inherited=rcx_inherited,
                    )
        elif spef_paths:
            for spef_path in spef_paths:
                add_file(
                    role="final.spef",
                    source=spef_path,
                    destination=f"final/timing/spef/{spef_path.name}",
                    required=True,
                    source_workspace_id=rcx_ws_id,
                    inherited=rcx_inherited,
                )
        else:
            missing_required.append("RCX SPEF files")
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="RCX SPEF files",
                    location=f"{rcx_dir.name}/output" if rcx_dir else "home/flow.json",
                    reason="No unambiguous published SPEF files were found",
                    required=True,
                    destination="RCX SPEF files",
                )
            )

        add_file("status.flow", flow_path, "final/reports/flow.json", required=True)

        for step_name in (*directories.by_step, *lineage.resolved_steps):
            if step_name == SkippableStepEnum.POST_ROUTE_LEC.value:
                continue
            step_path, step_ws_id, step_inherited = step_source(step_name)
            assert step_path is not None
            kinds = (
                ("analysis", "report", "feature")
                if step_name in POST_HARDEN_STEPS
                else ("analysis", "report")
            )
            for kind in kinds:
                self._copy_tree_files(
                    workspace_dir=workspace_dir,
                    package_dir=package_dir,
                    source_dir=step_path / kind,
                    destination_dir=f"final/reports/{step_name}/{kind}",
                    role=f"report.{kind}",
                    copied=copied,
                    missing_optional=missing_optional,
                    issues=issues,
                    materialize=options.materialize,
                    source_workspace_id=step_ws_id,
                    inherited=step_inherited,
                )

        if options.include_debug:
            self._collect_debug_files(
                workspace_dir=workspace_dir,
                recorded=directories.recorded,
                package_dir=package_dir,
                copied=copied,
                missing_optional=missing_optional,
                issues=issues,
                materialize=options.materialize,
            )

        # Only an in-workspace build refreshes home. External exports render into staging.
        from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist

        checklist_data = rebuild_home_checklist(
            self.workspace,
            resource_issues=[*issues, *refresh_issues],
            persist=options.materialize and not options.output_dir,
            lineage=lineage,
            final_gds=final_gds,
            freshness=freshness,
            qor_truth=qor_truth,
        )
        checklist_destination = f"final/reports/{CHECKLIST_FILENAME}"
        if options.materialize:
            add_file(
                "status.checklist",
                None,
                checklist_destination,
                required=True,
                content=json.dumps(checklist_data, indent=2) + "\n",
            )
        checklist_counts = checklist_data.get("summary", {})
        checklist_items = checklist_data["checklist"]
        missing_required = [item["id"] for item in checklist_items if item["blocked"]]
        missing_optional = [item["id"] for item in checklist_items if item["state"] == "warning"]
        if missing_required or missing_optional:
            warnings.append(f"home checklist requires attention; see {checklist_destination}")

        ok = not missing_required
        flow_success = all(state == StateEnum.Success.value for state in required_steps.values())
        provenance_summary = lineage.to_summary_dict()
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
                "qor_analysis_issue_count": len(refresh_issues),
            },
            "initial": {
                "verilog": rtl_destination,
                "sdc": f"initial/{design}.sdc",
                "parameters": f"initial/{parameters_config.name}",
            },
            "config": "config/",
            "harden": {
                "gds": f"harden/{design}.gds",
                "lef": f"harden/{design}.lef",
                "lib": f"harden/{design}.lib",
            },
            "final": {
                "verilog": f"final/design/{design}.v.gz",
                "def": f"final/design/{design}.def.gz",
                "gds": gds_destination,
                "image": f"final/design/{design}.png",
            },
            "sta_matrix": sta_matrix,
            "missing_required": missing_required,
            "missing_optional": missing_optional,
            "warnings": warnings,
        }
        if require_lec and lec_result is not None:
            lec_payload = self._read_json(lec_result)
            lec_summary = {
                "status": lec_payload.get("status", ""),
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
            "gds_source_step": final_gds.source_step,
            "flow": {
                "source": "home/flow.json",
                "all_required_steps_success": flow_success,
            },
            "files": copied,
            "missing_required": missing_required,
            "missing_optional": missing_optional,
            "warnings": warnings,
        }
        if final_gds.attempt_id is not None:
            manifest["gds_attempt_id"] = final_gds.attempt_id
        manifest_path = package_dir / "manifest.json"

        archive_path = None
        if options.materialize:
            drc_analysis = package_dir / "final/reports" / StepEnum.DRC.value / "analysis"
            packaged = read_workspace_artifact(
                package_dir, drc_analysis / QOR_METRICS_FILENAME, CHECKLIST_READ_MAX_BYTES
            )
            summary["qor_metrics"] = packaged.data or {}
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
            copied=copied,
            missing_required=missing_required,
            missing_optional=missing_optional,
            warnings=warnings,
            issues=issues,
            checklist=checklist_data,
        )

    def _add_file(
        self,
        workspace_dir: Path,
        package_dir: Path,
        role: str,
        source: Path | None,
        destination: str,
        *,
        required: bool,
        copied: list[dict],
        missing_required: list[str],
        missing_optional: list[str],
        issues: list[SignoffPackageIssue],
        materialize: bool,
        content: str | None = None,
        source_workspace_id: str | None = None,
        inherited: bool = False,
        sha256: str | None = None,
    ) -> None:
        if content is not None:
            missing = not content
        else:
            missing = source is None or not source.is_file() or source.stat().st_size <= 0
        if missing:
            if required:
                missing_required.append(destination)
            else:
                missing_optional.append(destination)
            issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label=role,
                    location=self._review_source_path(workspace_dir, source, destination),
                    reason=(
                        "Required file is missing or empty"
                        if required
                        else "Optional file is missing or empty"
                    ),
                    required=required,
                    destination=destination,
                )
            )
            return

        if materialize:
            target = package_dir / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                if source is None:
                    return
                shutil.copy2(source, target)
            else:
                target.write_text(content, encoding="utf-8")
            size_bytes = target.stat().st_size
            if sha256 is None:
                digest = file_digest(target)
                sha256 = digest[0] if digest else None
        elif content is not None:
            size_bytes = len(content.encode())
        elif source is not None:
            size_bytes = source.stat().st_size
        else:
            size_bytes = 0
        entry = {
            "role": role,
            "required": required,
            "source": (
                self._source_path(workspace_dir, source) if source is not None else destination
            ),
            "destination": destination,
            "size_bytes": size_bytes,
            "sha256": sha256,
        }
        if source_workspace_id:
            entry["source_workspace_id"] = source_workspace_id
        if inherited:
            entry["inherited"] = True
        copied.append(entry)

    def _copy_tree_files(
        self,
        workspace_dir: Path,
        package_dir: Path,
        source_dir: Path | None,
        destination_dir: str,
        role: str,
        copied: list[dict],
        missing_optional: list[str],
        issues: list[SignoffPackageIssue],
        *,
        materialize: bool,
        source_workspace_id: str | None = None,
        inherited: bool = False,
    ) -> None:
        if source_dir is None or not source_dir.is_dir():
            return
        for source in sorted(path for path in source_dir.rglob("*") if path.is_file()):
            if destination_dir == "final/reports/sta/report" and source.name.endswith(
                (".sdf", ".sdf.gz")
            ):
                continue
            relative = source.relative_to(source_dir).as_posix()
            self._add_file(
                workspace_dir=workspace_dir,
                package_dir=package_dir,
                role=role,
                source=source,
                destination=f"{destination_dir}/{relative}",
                required=False,
                copied=copied,
                missing_required=[],
                missing_optional=missing_optional,
                issues=issues,
                materialize=materialize,
                source_workspace_id=source_workspace_id,
                inherited=inherited,
            )

    def _collect_debug_files(
        self,
        workspace_dir: Path,
        recorded: tuple[str, ...],
        package_dir: Path,
        copied: list[dict],
        missing_optional: list[str],
        issues: list[SignoffPackageIssue],
        *,
        materialize: bool,
    ) -> None:
        patterns = [
            "*_ecc/feature/**/*",
            "*_ecc/subflow.json",
        ]
        for pattern in patterns:
            for path_text in sorted(glob.glob(str(workspace_dir / pattern), recursive=True)):
                source = Path(path_text)
                if (
                    source.relative_to(workspace_dir).parts[0] not in recorded
                    or not source.is_file()
                ):
                    continue
                destination = f"debug/{source.relative_to(workspace_dir).as_posix()}"
                self._add_file(
                    workspace_dir=workspace_dir,
                    package_dir=package_dir,
                    role="debug",
                    source=source,
                    destination=destination,
                    required=False,
                    copied=copied,
                    missing_required=[],
                    missing_optional=missing_optional,
                    issues=issues,
                    materialize=materialize,
                )
        output_db_dirs = sorted(workspace_dir.glob("*_ecc/output/*_db"))
        output_view_dirs = sorted(workspace_dir.glob("*_ecc/output/*_view"))
        for source in output_db_dirs + output_view_dirs:
            if source.relative_to(workspace_dir).parts[0] not in recorded or not source.is_dir():
                continue
            self._copy_tree_files(
                workspace_dir=workspace_dir,
                package_dir=package_dir,
                source_dir=source,
                destination_dir=f"debug/{source.relative_to(workspace_dir).as_posix()}",
                role="debug",
                copied=copied,
                missing_optional=missing_optional,
                issues=issues,
                materialize=materialize,
            )

    def _step_dirs(self) -> dict[str, str]:
        """The directory of every step a signoff package reads, as recorded."""
        return dict(StepDirectories.of(self.workspace).by_step)


# Public entry point for the text design summary; the implementation lives in


# the engine.signoff.report* sibling modules, re-exported here as the API.
from chipcompiler.engine.signoff.report import generate_text_report  # noqa: E402,F401
