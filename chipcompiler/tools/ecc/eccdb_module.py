"""ChipCompiler's native EccDB point-tool and artifact adapter."""

import gzip
import os
import shutil
import warnings
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

from chipcompiler.utility import json_read_strict, json_write
from chipcompiler.utility.path import (
    FileIdentity,
    PathArg,
    file_identity,
    has_gzip_magic,
    is_gzip_path,
)
from chipcompiler.utility.threads import env_thread_budget, resolve_thread_count, thread_budget

from .binary_v3_toc import BUNDLE_DOMAIN, inspect_binary_v3
from .module import _normalize_sta_output_modes
from .sta_artifacts import discard_sta_run_outputs, publish_sta_artifacts


def database_type():
    return import_module("ecc_tools_bin.ecc_py").eccdb.Database


def require_design_bundle(path: Path) -> None:
    if inspect_binary_v3(path).domain != BUNDLE_DOMAIN:
        raise ValueError(f"Design loading requires a self-contained Binary v3 bundle: {path}")


def eccdb_capability(name: str) -> bool:
    return bool(getattr(import_module("ecc_tools_bin.ecc_py").eccdb, name, False))


@contextmanager
def _threaded_tool_call(
    config: PathArg,
    legacy_key: str,
    *,
    section: str = "",
    base_options: dict[str, bool | int] | None = None,
) -> Iterator[tuple[PathArg, dict[str, bool | int]]]:
    """Apply the worker thread budget through native options or a temporary config."""
    options = dict(base_options or {})
    threads = env_thread_budget()
    if threads is None:
        yield config, options
        return
    if eccdb_capability("NATIVE_THREAD_OVERRIDES"):
        options["thread_number"] = threads
        yield config, options
        return
    source = Path(config)
    payload = json_read_strict(source)
    (payload[section] if section else payload)[legacy_key] = threads
    with NamedTemporaryFile(
        dir=source.parent, prefix=f".{source.stem}-", suffix=".json"
    ) as scratch:
        if not json_write(scratch.name, payload):
            raise OSError(f"Cannot apply ECC_THREADS to {source}")
        yield scratch.name, options


class EccDbModule:
    """Keep one mutable native database alive for the lifetime of a step."""

    def __init__(self, database=None):
        self.eccdb_database: Any = database
        self.loaded_binary_path: Path | None = None
        self._loaded_file_identity: FileIdentity | None = None
        self._loaded_revision: int | None = None
        self.lefs = []
        self.exclude_cell_names = set()
        self.cts_timing = {}
        self.output_dir: PathArg = ""
        self.feature_dir: PathArg = ""
        self.cts_inputs: dict[str, list[str] | str | int] = {}
        self.fp_config: PathArg = ""
        self.drc_options: dict[str, str | int] = {}
        self.lvs_reference: dict[str, str] = {}
        self.lvs_options: dict[str, str | int] = {}
        self.mj_dir: str = ""
        self.rcx_config: PathArg = ""
        self.pw_options: dict[str, list[str] | str | int] = {}
        self.emir_options: dict[str, str | int | bool | dict[str, str] | list[str]] = {}

    def close(self):
        self.eccdb_database = None
        self._clear_loaded_bundle()

    def _clear_loaded_bundle(self) -> None:
        self.loaded_binary_path = None
        self._loaded_file_identity = None
        self._loaded_revision = None

    def init_config(self, db_config, output_dir, feature_dir):
        self.update_step_paths(output_dir, feature_dir)

    def update_step_paths(self, output_dir, feature_dir):
        self.output_dir = output_dir
        self.feature_dir = feature_dir

    def update_sta_data_config(self, db_config, output_dir, lib_paths, sdc_path):
        self.cts_inputs = {}
        self.cts_timing = {}
        options: dict[str, list[str] | str | int] = {
            "liberty_files": list(map(str, lib_paths)),
            "sdc_file": str(sdc_path),
        }
        if db_config is not None and db_config != "":
            payload = json_read_strict(Path(db_config))
            if not isinstance(payload, dict):
                raise ValueError("CTS database configuration must be a JSON object")
            layers = payload.get("LayerSettings", {})
            inputs = payload.get("INPUT", {})
            if not isinstance(layers, dict) or not isinstance(inputs, dict):
                raise ValueError("CTS LayerSettings and INPUT must be JSON objects")
            anchor = layers.get("routing_layer_1st", "")
            workers = inputs.get("thread_number", 4)
            if not isinstance(anchor, str):
                raise ValueError("CTS LayerSettings.routing_layer_1st must be a string")
            if type(workers) is not int or not -(2**31) <= workers < 2**31:
                raise ValueError("CTS INPUT.thread_number must be a signed 32-bit integer")
            # The native adapter distinguishes an absent anchor from an explicitly empty one.
            options.update(routing_layer_1st=anchor, thread_number=workers)
        self.cts_inputs = options

    def init_techlef(self, tech_lef_path):
        self.lefs = [tech_lef_path] if tech_lef_path else []

    def init_lefs(self, lef_paths):
        self.lefs.extend(lef_paths)

    def read_def(self, path):
        path = Path(path)
        with ExitStack() as stack:
            if (
                is_gzip_path(path)
                and path.suffix != ".gz"
                and not eccdb_capability("NATIVE_DEF_GZIP")
                and has_gzip_magic(path)
            ):
                scratch = Path(stack.enter_context(TemporaryDirectory()))
                plain = scratch / path.stem
                with gzip.open(path, "rb") as source, plain.open("wb") as target:
                    shutil.copyfileobj(source, target)
                path = plain
            self.eccdb_database = database_type().open_lef_def(self.lefs, path)
        self._clear_loaded_bundle()
        return True

    def read_verilog(self, verilog, top_module):
        self.eccdb_database = database_type().open_lef_verilog(self.lefs, verilog, top_module)
        self._clear_loaded_bundle()
        return True

    def is_db_data_exists(self, path):
        return bool(path and Path(path).is_file())

    def load_data(self, path):
        bundle = Path(path).resolve()
        identity = file_identity(bundle)
        require_design_bundle(bundle)
        database = database_type().open_binary(bundle)
        if file_identity(bundle) != identity:
            raise ValueError(f"Design bundle changed while loading: {bundle}")
        self.eccdb_database = database
        self._loaded_file_identity = identity
        self._loaded_revision = getattr(self.eccdb_database, "revision", None)
        self.loaded_binary_path = bundle
        return True

    def loaded_from_bundle(self, path: Path) -> bool:
        if self._loaded_revision is None or self.loaded_binary_path is None:
            return False
        try:
            bundle = path.resolve()
            if bundle != self.loaded_binary_path:
                return False
            identity = file_identity(bundle)
        except OSError:
            return False
        revision = getattr(self.eccdb_database, "revision", None)
        return identity == self._loaded_file_identity and revision == self._loaded_revision

    def save_data(self, path, *, codec="zlib"):
        if eccdb_capability("NATIVE_THREAD_OVERRIDES"):
            self.eccdb_database.write_binary(
                path, codec=codec, compression_threads=thread_budget(default=8)
            )
        else:
            self.eccdb_database.write_binary(path, codec=codec)
        return True

    def replay_geometry(self) -> str:
        return self.eccdb_database.replay_geometry()

    def def_save(self, def_path):
        path = Path(def_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not is_gzip_path(path):
            self.eccdb_database.write_def(path)
            return True
        with TemporaryDirectory(dir=path.parent) as scratch:
            staged = Path(scratch) / path.name
            if eccdb_capability("NATIVE_DEF_GZIP"):
                self.eccdb_database.write_def(staged)
            else:
                plain = Path(scratch) / path.stem
                self.eccdb_database.write_def(plain)
                with plain.open("rb") as source, gzip.open(staged, "wb") as target:
                    shutil.copyfileobj(source, target)
            staged.replace(path)
        return True

    def set_exclude_cell_names(self, cell_names):
        self.exclude_cell_names = set(cell_names)

    def verilog_save(self, output_verilog, cell_names=None):
        excluded = self.exclude_cell_names if cell_names is None else set(cell_names)
        self.eccdb_database.write_verilog(output_verilog, exclude_cell_names=excluded)
        return True

    def gds_save(
        self,
        output_path: PathArg,
        layer_map_path: PathArg,
        *,
        lib_gds_paths: Sequence[PathArg] = (),
    ) -> list[str] | dict[str, list[str]]:
        """Return verified master sets, or only missing names on older writers."""
        if not layer_map_path:
            raise ValueError(
                "PDK layer mapping file is required for GDS export; set pdk.mapping_file"
            )
        if eccdb_capability("GDS_TRANSITIVE_LIBRARY_MERGE") and eccdb_capability(
            "GDS_EXPORT_REPORT"
        ):
            report = self.eccdb_database.write_gds(
                output_path, layer_map_path, lib_gds_paths, return_report=True
            )
            if "merged_masters" in report:
                return {key: list(report[key]) for key in ("merged_masters", "abstract_masters")}
            return list(report["abstract_masters"])
        self.eccdb_database.write_gds(output_path, layer_map_path, lib_gds_paths)
        return []

    def write_abstract_lef(self, output_lef_path):
        self.eccdb_database.write_abstract_lef(output_lef_path)

    def tcl_save(self, output_path):
        self.eccdb_database.write_macro_tcl(output_path)
        return True

    def feature_sammry(self, json_path):
        return json_write(json_path, self.eccdb_database.report_summary())

    def report_summary(self, path):
        sections = self.eccdb_database.report_summary()
        lines = []
        for section, values in sections.items():
            lines.extend((section, *[f"  {key}: {value}" for key, value in values.items()], ""))
        Path(path).write_text("\n".join(lines), encoding="utf-8")

    def feature_eval_map(self, path, bin_cnt_x=256, bin_cnt_y=256):
        # Native EGR owns the routing grid. Keep its working files off the caller's CWD.
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="ecc-eval-map-") as scratch:
            self.eccdb_database.eval_map(
                json_path=destination, work_dir=Path(scratch), threads=thread_budget(default=1)
            )
        return True

    def feature_step(self, step, json_path):
        if step == "filler":
            return json_write(json_path, {step: self.eccdb_database.placement_eval()})

    def set_net(self, net_name, net_type):
        if net_type != "CLOCK":
            raise ValueError(f"Unsupported net type: {net_type}")
        return self.eccdb_database.netlist.mark_clock_net(net_name)

    def init_fp(self, config):
        self.fp_config = config

    def run_simple_fp(self):
        return self._run_fp(simple=True)

    def run_fp(self):
        return self._run_fp(simple=False)

    def run_macro_placement(self):
        return self._run_fp(simple=False, macro_only=True)

    def _run_fp(self, *, simple: bool, macro_only: bool = False) -> bool:
        with _threaded_tool_call(
            self.fp_config,
            "thread_number",
            section="ifp",
            base_options={"simple": True}
            if simple
            else ({"macro_only": True} if macro_only else {}),
        ) as (config, options):
            if options:
                self.eccdb_database.run_fp(config, options)
            else:
                self.eccdb_database.run_fp(config)
        return True

    def destroy_fp(self):
        return True

    def run_cts(
        self,
        config,
        output,
        *,
        step_json: PathArg | None = "",
        timing_json: PathArg = "",
        capture_clock_tree=False,
    ):
        self.cts_timing = {}
        options = {**self.cts_inputs, "work_dir": str(output)}
        if step_json:
            options["step_json"] = str(step_json)
        if capture_clock_tree:
            options["capture_clock_tree"] = True
        with TemporaryDirectory() as scratch:
            timing_path = Path(timing_json) if timing_json else Path(scratch) / "cts.timing.json"
            self.eccdb_database.run_cts(config, {**options, "timing_json": str(timing_path)})
            self.cts_timing = json_read_strict(timing_path)
        return True

    def report_cts(self, output):
        # The native stage emits its reports before releasing the CTS context.
        return True

    def feature_cts_timing(self):
        return self.cts_timing

    def feature_cts_map(self, json_path, map_grid_size=5):
        return json_write(json_path, self.eccdb_database.placement_eval())

    def run_routing(self, config, *, step_json=None):
        options = {}
        if step_json:
            options["step_json"] = str(step_json)
        if (threads := env_thread_budget()) is not None:
            options["thread_number"] = threads
        if options:
            self.eccdb_database.run_rt(config, options)
        else:
            self.eccdb_database.run_rt(config)
        return True

    def init_drc(
        self, output_dir, thread_number: int | None = None, *, therad_number: int | None = None
    ):
        if therad_number is not None:
            if thread_number is not None:
                raise TypeError("init_drc() got both 'thread_number' and 'therad_number'")
            warnings.warn(
                "init_drc(therad_number=...) is deprecated; use thread_number",
                DeprecationWarning,
                stacklevel=2,
            )
            thread_number = therad_number
        self.drc_options = {
            "temp_directory_path": str(output_dir),
            "thread_number": resolve_thread_count(thread_number, default=128),
        }

    def run_drc(self) -> bool:
        self.eccdb_database.run_drc(options=self.drc_options)
        return True

    def destroy_drc(self) -> bool:
        return True

    def read_lvs_verilog(self, verilog, top_module):
        self.lvs_reference = {"reference_verilog": str(verilog), "top_module": top_module}
        return True

    def init_lvs(self, output_dir, thread_number: int | None = None):
        self.lvs_options = {
            **self.lvs_reference,
            "temp_directory_path": str(output_dir),
            "thread_number": resolve_thread_count(thread_number, default=128),
        }

    def run_lvs(self):
        self.eccdb_database.run_lvs(options=self.lvs_options)
        return True

    def destroy_lvs(self):
        return True

    def init_mj(self, output_dir):
        self.mj_dir = str(output_dir or "")
        return True

    def run_mj(self, operation, config="", **options):
        # iMJ clears its scratch directory. Validate both the lifecycle root
        # and operation-specific overrides before entering native code.
        scratch = options.get("temp_directory_path", self.mj_dir)
        for directory in (self.mj_dir, scratch):
            if not directory or not str(directory).strip():
                raise ValueError("A dedicated iMJ output directory is required")
            path = Path(directory).resolve()
            if path == Path.cwd() or path in Path.cwd().parents:
                raise ValueError("A dedicated iMJ output directory is required")
        self.eccdb_database.run_mj(
            config,
            {"temp_directory_path": self.mj_dir, "operation": operation, **options},
        )
        return True

    def run_filler(self, config):
        # Each iMJ invocation clears its own scratch directory at startup.
        # Keep it separate from the preceding antenna repair receipt.
        return self.run_mj("filler", config, temp_directory_path=str(Path(self.mj_dir) / "filler"))

    def repair_antenna(self, *, step_json: Path, report_path: Path) -> bool:
        return self.run_mj(
            "repair_antenna",
            temp_directory_path=str(step_json.parent / "work"),
            step_json=str(step_json),
            report_path=str(report_path),
        )

    def check_antenna(self, step_json=None):
        report = Path(self.mj_dir) / "antenna_checker" / "antenna_check.rpt"
        return self.run_mj(
            "antenna",
            antenna_report_file=str(report),
            step_json=str(step_json or ""),
        )

    def destroy_mj(self):
        return True

    def init_rcx(self, config):
        self.rcx_config = config
        return True

    def run_rcx(self):
        with _threaded_tool_call(self.rcx_config, "thread_num") as (config, options):
            if options:
                self.eccdb_database.run_rcx(config, options)
            else:
                self.eccdb_database.run_rcx(config)
        return True

    def destroy_rcx(self):
        return True

    def init_pw(
        self,
        output_dir,
        lib_paths=None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        replay_geometry_dir: PathArg = "",
        *,
        vcd_path: PathArg = "",
        thread_number: int | None = None,
    ):
        self.pw_options = {
            "temp_directory_path": str(output_dir),
            "liberty_files": list(map(str, lib_paths or ())),
            "sdc_file": str(sdc_path),
            "spef_file": str(spef_path),
            "thread_number": resolve_thread_count(thread_number, default=128),
        }
        if vcd_path:
            self.pw_options["vcd_file"] = os.fspath(vcd_path)
        if replay_geometry_dir:
            self.pw_options["replay_geometry_directory"] = os.fspath(replay_geometry_dir)
        return True

    def run_pw(self, mode: str = "average", *, window_ns: float | None = None):
        options: dict[str, object] = {**self.pw_options, "mode": mode}
        if window_ns is not None:
            options["window_ns"] = window_ns
        return self.eccdb_database.run_pw(options=options)

    def destroy_pw(self):
        return True

    def init_emir(
        self,
        output_dir,
        power,
        technology_file_path,
        ploc_file_path,
        spef_path="",
        supply_ground_pins=None,
        *,
        allow_unmapped_pg_pins=False,
    ):
        self.emir_options = {
            "temp_directory_path": str(output_dir),
            "power": str(power),
            "technology_file_path": str(technology_file_path),
            "ploc_files": [str(ploc_file_path)],
            "supply_ground_pins": supply_ground_pins or {},
            "allow_unmapped_pg_pins": allow_unmapped_pg_pins,
            "thread_number": thread_budget(default=128),
        }
        return True

    def run_emir(self):
        self.eccdb_database.run_emir(options=self.emir_options)
        return True

    def destroy_emir(self):
        return True

    def _run_sta(self, config, work_dir, lib_paths, min_lib_paths, sdc_path, spef_path, **options):
        if (threads := env_thread_budget()) is not None:
            options.setdefault("thread_number", threads)
        self.eccdb_database.run_sta(
            config,
            {
                "temp_directory_path": str(work_dir),
                "liberty_files": list(map(str, [*(lib_paths or ()), *(min_lib_paths or ())])),
                "min_lib_paths": list(map(str, min_lib_paths or ())),
                "sdc_file": str(sdc_path),
                "spef_file": str(spef_path),
                **options,
            },
        )

    def capture_clock_tree_topology(self, stage="post_floorplan"):
        self.eccdb_database.packs.capture_clock_tree_topology(stage)

    def capture_sta_clock_tree(
        self,
        config,
        work_dir,
        lib_paths,
        sdc_path,
        spef_path,
        *,
        stage="filler",
        rc_corner="TYPICAL",
        liberty_corner="TYP",
        temperature_c=25.0,
        diagnostics=(),
    ):
        self._run_sta(
            config,
            work_dir,
            lib_paths,
            None,
            sdc_path,
            spef_path,
            output_timing_reports=0,
            output_timing_features=0,
            output_sdf=0,
            timing_corner=liberty_corner,
            capture_clock_tree=True,
            clock_tree_stage=stage,
            clock_tree_rc_corner=rc_corner,
            clock_tree_liberty_corner=liberty_corner,
            clock_tree_temperature_c=temperature_c,
            clock_tree_diagnostics=list(diagnostics),
        )

    def clear_clock_tree(self):
        if self.eccdb_database is not None:
            self.eccdb_database.packs.clear_clock_tree()

    def detach_drc_pack(self, *, known_present: bool = False) -> None:
        """Remove any inherited DRC pack without creating an empty one on legacy runtimes."""
        if self.eccdb_database is None:
            return
        packs = self.eccdb_database.packs
        try:
            packs.clear_drc_violations(detach=True)
        except TypeError:
            # Legacy clear creates an empty pack when none is present.
            if known_present or packs.drc_violations():
                packs.clear_drc_violations()

    def record_clean_drc_pack(self) -> None:
        """Record a clean zero-violation DRC run on supported runtimes."""
        if self.eccdb_database is None:
            return
        packs = self.eccdb_database.packs
        try:
            packs.clear_drc_violations(detach=False)
        except TypeError:
            packs.clear_drc_violations()

    def run_timing(
        self,
        config: PathArg = "",
        work_dir: PathArg = "",
        report_dir: PathArg = "",
        feature_dir: PathArg = "",
        lib_paths=None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        output_modes=("report", "structured"),
        max_paths_per_analysis=20,
        max_paths=1000,
        corner="",
        min_lib_paths=None,
    ):
        modes = _normalize_sta_output_modes(output_modes)
        if not work_dir or not str(work_dir).strip():
            raise ValueError("STA work_dir is required for artifact collection")
        if "report" in modes and (not report_dir or not str(report_dir).strip()):
            raise ValueError("STA report_dir is required when report output is requested")
        if "structured" in modes and (not feature_dir or not str(feature_dir).strip()):
            raise ValueError("STA feature_dir is required when structured output is requested")
        for name, limit in (
            ("max_paths_per_analysis", max_paths_per_analysis),
            ("max_paths", max_paths),
        ):
            if type(limit) is not int or limit <= 0:
                raise ValueError(f"STA {name} must be a positive integer")
        discard_sta_run_outputs(work_dir, report_dir, feature_dir, modes)
        self._run_sta(
            config,
            work_dir,
            lib_paths,
            min_lib_paths,
            sdc_path,
            spef_path,
            output_timing_reports=int("report" in modes),
            output_timing_features=int("structured" in modes),
            timing_path_limit=max_paths_per_analysis,
            max_paths=max_paths,
            timing_corner=corner,
        )
        publish_sta_artifacts(work_dir, report_dir, feature_dir, modes)

    def write_timing_model(
        self,
        output_lib_path,
        analysis_mode="max",
        config: PathArg = "",
        output_dir: PathArg = "",
        lib_paths=None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        design_name="",
        min_lib_paths=None,
        output_min_lib_path=None,
    ):
        if not design_name.strip():
            raise ValueError("Timing model design_name is required")
        analysis_mode = analysis_mode.lower()
        if analysis_mode not in {"max", "min"}:
            raise ValueError(f"Unsupported timing model analysis mode: {analysis_mode}")
        outputs = {analysis_mode: Path(output_lib_path)}
        if output_min_lib_path:
            outputs["min"] = Path(output_min_lib_path)
        work_dir = Path(output_dir) if output_dir else Path(output_lib_path).parent
        characterizer = work_dir / "timing_characterizer"
        for stale in characterizer.glob("*.lib"):
            stale.unlink()
        self._run_sta(
            config,
            work_dir,
            lib_paths,
            min_lib_paths,
            sdc_path,
            spef_path,
            extract_lib=True,
        )
        sources = {mode: characterizer / f"{design_name}_{mode}.lib" for mode in ("max", "min")}
        for source in sources.values():
            if not source.is_file() or not source.stat().st_size:
                raise RuntimeError(f"Timing model is missing or empty: {source}")
        with ExitStack() as stack:
            staged_outputs = []
            for mode, destination in outputs.items():
                if sources[mode].resolve() == destination.resolve():
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                scratch = stack.enter_context(TemporaryDirectory(dir=destination.parent))
                staged = Path(scratch) / destination.name
                shutil.copyfile(sources[mode], staged)
                staged_outputs.append((staged, destination))
            for staged, destination in staged_outputs:
                staged.replace(destination)


EccModule = EccDbModule
