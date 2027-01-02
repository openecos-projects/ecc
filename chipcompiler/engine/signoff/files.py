"""Copy or inspect signoff files while recording their provenance and issues."""

import glob
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.artifacts.names import (
    STA_POWER_REPORT_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
)
from chipcompiler.data.artifacts.power import power_report_source_path
from chipcompiler.data.types import StepEnum
from chipcompiler.engine.signoff.models import FinalGdsResult, SignoffPackageIssue
from chipcompiler.tools.ecc.sta_artifacts import read_sta_published_corners
from chipcompiler.utility import file_digest
from chipcompiler.utility.file import ensure_path_user_rw

StepSource = Callable[[str], tuple[Path, str | None, bool]]


def _regular_file_size(path: Path) -> int | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


@dataclass
class PackageFiles:
    workspace_dir: Path
    package_dir: Path
    materialize: bool
    copied: list[dict] = field(default_factory=list)
    issues: list[SignoffPackageIssue] = field(default_factory=list)

    def _source_path(self, source: Path) -> str:
        try:
            return source.relative_to(self.workspace_dir).as_posix()
        except ValueError:
            return str(source)

    def review_source_path(
        self,
        source: Path | None,
        fallback: str,
    ) -> str:
        if source is None:
            return fallback
        try:
            return source.relative_to(self.workspace_dir).as_posix()
        except ValueError:
            return source.name

    def add_file(
        self,
        role: str,
        source: Path | None,
        destination: str,
        *,
        required: bool = False,
        ignore_missing: bool = False,
        content: str | None = None,
        source_workspace_id: str | None = None,
        inherited: bool = False,
    ) -> None:
        if content is not None:
            size = len(content.encode())
        else:
            size = _regular_file_size(source) if source is not None else None
        if size is None or size <= 0:
            if ignore_missing and not required:
                return
            self.issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label=role,
                    location=self.review_source_path(source, destination),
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

        if self.materialize:
            target = self.package_dir / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                if source is None:
                    return
                shutil.copy2(source, target)
                ensure_path_user_rw(target)
            else:
                target.write_text(content, encoding="utf-8")
            size = target.stat().st_size
            digest = file_digest(target)
            sha256 = digest[0] if digest else None
        else:
            sha256 = None
        entry = {
            "role": role,
            "required": required,
            "source": (self._source_path(source) if source is not None else destination),
            "destination": destination,
            "size_bytes": size,
            "sha256": sha256,
        }
        if source_workspace_id:
            entry["source_workspace_id"] = source_workspace_id
        if inherited:
            entry["inherited"] = True
        self.copied.append(entry)

    def copy_tree_files(
        self,
        source_dir: Path,
        destination_dir: str,
        role: str,
        *,
        source_workspace_id: str | None = None,
        inherited: bool = False,
    ) -> None:
        if not source_dir.is_dir():
            return
        sta_reports = destination_dir == "final/reports/sta/report"
        published = (
            read_sta_published_corners(source_dir.parent / "feature") if sta_reports else None
        )
        for source in sorted(source_dir.rglob("*")):
            relative = source.relative_to(source_dir)
            if sta_reports and source.name.endswith((".sdf", ".sdf.gz")):
                continue
            if (
                published is not None
                and len(relative.parts) >= 3
                and relative.parts[:2] not in published
            ):
                continue
            self.add_file(
                role=role,
                source=source,
                destination=f"{destination_dir}/{relative.as_posix()}",
                required=False,
                ignore_missing=True,
                source_workspace_id=source_workspace_id,
                inherited=inherited,
            )

    @staticmethod
    def _is_safe_workspace_path(workspace_dir: Path, workspace_root: Path, candidate: Path) -> bool:
        if candidate.is_symlink():
            return False
        current = candidate.parent
        while current != workspace_dir and current != current.parent:
            if current.is_symlink():
                return False
            current = current.parent
        try:
            return candidate.resolve().is_relative_to(workspace_root)
        except OSError:
            return False

    def collect_debug_files(self) -> None:
        workspace_dir = self.workspace_dir
        workspace_root = workspace_dir.resolve()
        patterns = [
            "*_ecc/feature/**/*",
            "*_ecc/subflow.json",
            "*_placeopt/feature/**/*",
            "*_placeopt/subflow.json",
            "*_placeopt/analysis/telemetry.json",
            "*_placeopt/analysis/effective-config.json",
            "*_placeopt/analysis/parameter-consumption.v1.json",
            "*_yosys/feature/**/*",
            "*_kepler_formal/feature/**/*",
            "*_klayout/feature/**/*",
        ]
        for pattern in patterns:
            for path_text in sorted(glob.glob(str(workspace_dir / pattern), recursive=True)):
                source = Path(path_text)
                if not self._is_safe_workspace_path(workspace_dir, workspace_root, source):
                    continue
                destination = f"debug/{source.relative_to(workspace_dir).as_posix()}"
                self.add_file(
                    role="debug",
                    source=source,
                    destination=destination,
                    required=False,
                    ignore_missing=True,
                )
        output_db_dirs = sorted(
            [
                *workspace_dir.glob("*_ecc/output/*_db"),
                *workspace_dir.glob("*_placeopt/output/*_db"),
            ]
        )
        output_view_dirs = sorted(
            [
                *workspace_dir.glob("*_ecc/output/*_view"),
                *workspace_dir.glob("*_placeopt/output/*_view"),
            ]
        )
        for source in output_db_dirs + output_view_dirs:
            if not self._is_safe_workspace_path(workspace_dir, workspace_root, source):
                continue
            for candidate in sorted(source.rglob("*")):
                if not candidate.is_file() or not self._is_safe_workspace_path(
                    workspace_dir, workspace_root, candidate
                ):
                    continue
                self.add_file(
                    role="debug",
                    source=candidate,
                    destination=f"debug/{candidate.relative_to(workspace_dir).as_posix()}",
                    required=False,
                    ignore_missing=True,
                )

    def collect_configs(self, config_dir: Path) -> None:
        if not config_dir.is_dir():
            self.issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="Config directory",
                    location="config",
                    reason="Required directory does not exist",
                    required=True,
                    destination="config directory",
                )
            )
            return

        required_configs = ("db_ecc.json", "rcx_ecc.json", "sta_ecc.json")
        for config_name in required_configs:
            self.add_file(
                role=f"config.{Path(config_name).stem}",
                source=config_dir / config_name,
                destination=f"config/{config_name}",
                required=True,
            )

        for config_file in sorted(config_dir.rglob("*")):
            rel = config_file.relative_to(config_dir).as_posix()
            if rel in required_configs:
                continue
            self.add_file(
                role=f"config.{config_file.stem}",
                source=config_file,
                destination=f"config/{rel}",
                required=False,
                ignore_missing=True,
            )

    def collect_design(
        self,
        design: str,
        gds: FinalGdsResult,
        step_source: StepSource,
        *,
        proven_gate: Path | None = None,
    ) -> None:
        from chipcompiler.storage.generation.store import PinnedStepSnapshot, pin_step_generation

        filler_dir, filler_ws_id, filler_inherited = step_source(StepEnum.FILLER.value)
        gds_dir, _, _ = step_source(gds.source_step)
        destination = f"final/design/{design}.gds"
        if gds.status != "pass":
            self.issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    required=True,
                    label="final.design.gds",
                    reason=gds.reason,
                    location=self.review_source_path(gds.path, destination),
                    destination=destination,
                )
            )

        def add_gds(snapshot: PinnedStepSnapshot) -> None:
            self.add_file(
                role="final.design.gds",
                source=snapshot.resolve(gds.path.relative_to(gds_dir).as_posix(), required=True),
                destination=destination,
                required=True,
                source_workspace_id=gds.workspace_id,
                inherited=gds.inherited,
            )

        # R6-06: Pin ONE verified Generation snapshot for the filler step across ALL filler copies
        # (verilog, def, optional image, and gds when filler owns tapeout GDS) so Head changes
        # mid-collection can NEVER combine artifacts across two generations!
        with pin_step_generation(filler_dir, StepEnum.FILLER.value) as filler_snap:
            # Explicit input_step may have proved a different netlist. Check the
            # exact generation pinned for export, even if the workspace copy agrees.
            verilog = filler_snap.resolve(f"output/{design}_filler.v.gz", required=True)
            if (
                proven_gate
                and verilog
                and verilog != proven_gate
                and verilog.is_file()
                and file_digest(verilog) != file_digest(proven_gate)
            ):
                self.issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="lec.result",
                        location=self._source_path(verilog),
                        reason="Final netlist differs from the LEC-proven gate netlist",
                        required=True,
                        destination=f"final/design/{design}.v.gz",
                    )
                )
            self.add_file(
                role="final.design.verilog",
                source=verilog,
                destination=f"final/design/{design}.v.gz",
                required=True,
                source_workspace_id=filler_ws_id,
                inherited=filler_inherited,
            )
            self.add_file(
                role="final.design.def",
                source=filler_snap.resolve(f"output/{design}_filler.def.gz", required=True),
                destination=f"final/design/{design}.def.gz",
                required=True,
                source_workspace_id=filler_ws_id,
                inherited=filler_inherited,
            )
            if gds.status == "pass" and gds.source_step == StepEnum.FILLER.value:
                add_gds(filler_snap)
            self.add_file(
                role="final.design.image",
                source=filler_snap.resolve(f"output/{design}_filler.png", required=False),
                destination=f"final/design/{design}.png",
                source_workspace_id=filler_ws_id,
                inherited=filler_inherited,
            )
        if gds.status == "pass" and gds.source_step != StepEnum.FILLER.value:
            with pin_step_generation(gds_dir, gds.source_step) as gds_snap:
                add_gds(gds_snap)

    def collect_timing(
        self, top_module: str, sta_matrix: list[dict], step_source: StepSource
    ) -> None:
        sta_dir, sta_ws_id, sta_inherited = step_source(StepEnum.STA.value)
        published = read_sta_published_corners(sta_dir / "feature")
        expected_spefs: set[str] = set()
        for item in sta_matrix:
            expected_spefs.add(
                f"{top_module}_{item['rcx_corner']}_{self._temperature_token(item['temperature'])}C.spef"
            )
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
            if (
                published is not None
                and (feature_dir.parent.name, feature_dir.name) not in published
            ):
                self.issues.append(
                    SignoffPackageIssue(
                        kind="resource",
                        label="final.sta_report",
                        location=self._source_path(feature_dir),
                        reason="Configured STA corner was not published by the successful attempt",
                        required=True,
                        destination=report_dest,
                    )
                )
                continue
            for report_name in STA_REPORT_FILENAMES:
                self.add_file(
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
                self.add_file(
                    role="final.sdf",
                    source=sdf,
                    destination=item["sdf"],
                    required=True,
                    source_workspace_id=sta_ws_id,
                    inherited=sta_inherited,
                )
            item["report"] = f"{report_dest}/qor_summary.rpt"
            feature_dest = report_dest.removesuffix("/report") + "/feature"
            self.add_file(
                role="final.sta_qor_summary",
                source=feature_dir / STA_QOR_SUMMARY_FILENAME,
                destination=f"{feature_dest}/{STA_QOR_SUMMARY_FILENAME}",
                required=True,
                source_workspace_id=sta_ws_id,
                inherited=sta_inherited,
            )
            self.add_file(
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
        self.add_file(
            role="final.power_report",
            source=power_report_source_path(power_dir),
            destination="final/timing/power/power.rpt",
            source_workspace_id=power_ws_id,
            inherited=power_inherited,
        )
        for item in sta_matrix:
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
                self.add_file(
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
        rcx_output_dir = rcx_dir / "output"
        from chipcompiler.storage.artifacts.spef import published_spefs

        spef_paths = published_spefs(rcx_output_dir)
        published_names = {path.name.removesuffix(".gz"): path.name for path in spef_paths}
        expected_spefs = {published_names.get(name, name) for name in expected_spefs}
        if expected_spefs:
            for spef_name in sorted(expected_spefs):
                self.add_file(
                    role="final.spef",
                    source=rcx_output_dir / spef_name,
                    destination=f"final/timing/spef/{spef_name}",
                    required=True,
                    source_workspace_id=rcx_ws_id,
                    inherited=rcx_inherited,
                )
            for spef_path in spef_paths:
                if spef_path.name not in expected_spefs:
                    self.add_file(
                        role="final.spef",
                        source=spef_path,
                        destination=f"final/timing/spef/{spef_path.name}",
                        source_workspace_id=rcx_ws_id,
                        inherited=rcx_inherited,
                    )
        elif spef_paths:
            for spef_path in spef_paths:
                self.add_file(
                    role="final.spef",
                    source=spef_path,
                    destination=f"final/timing/spef/{spef_path.name}",
                    required=True,
                    source_workspace_id=rcx_ws_id,
                    inherited=rcx_inherited,
                )
        else:
            self.issues.append(
                SignoffPackageIssue(
                    kind="resource",
                    label="RCX SPEF files",
                    location=f"{rcx_dir.name}/output",
                    reason="No SPEF files were found",
                    required=True,
                    destination="RCX SPEF files",
                )
            )

    def _temperature_token(self, temperature) -> str:
        try:
            numeric = float(temperature)
            if numeric.is_integer():
                temperature = int(numeric)
        except (TypeError, ValueError):
            pass
        return str(temperature).replace("-", "m").replace(".", "p")
