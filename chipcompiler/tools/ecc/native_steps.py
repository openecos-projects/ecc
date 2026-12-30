"""Worker-side native step and reporting methods for the ECC database handle."""

import os
from pathlib import Path
from typing import Any

from chipcompiler.tools.ecc.sta_artifacts import discard_sta_run_outputs, publish_sta_artifacts
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import PathArg, path_text
from chipcompiler.utility.threads import resolve_thread_count

from .liberty_cache import ensure_liberty_loaded
from .spef_io import init_spef

STA_OUTPUT_MODES = frozenset(("report", "structured"))


def _normalize_sta_output_modes(output_modes) -> tuple[str, ...]:
    if isinstance(output_modes, str):
        output_modes = (output_modes,)
    try:
        modes = tuple(dict.fromkeys(output_modes))
    except TypeError as exc:
        raise ValueError("STA output_modes must be an iterable of mode names") from exc
    if not modes:
        raise ValueError("STA output_modes must request report, structured, or both")
    invalid_modes = set(modes) - STA_OUTPUT_MODES
    if invalid_modes:
        raise ValueError(f"Unsupported STA output modes: {sorted(invalid_modes)}")
    return modes


class NativeSteps:
    ecc: Any

    ########################################################################
    # feature api
    ########################################################################
    def feature_sammry(self, json_path: PathArg):
        """
        generate feature summary
        """
        return self.ecc.feature_summary(json_path)

    def feature_step(self, step: str, json_path: PathArg):
        """
        generate step feature
        """
        return self.ecc.feature_tool(json_path, step)

    def feature_eval_map(self, path: PathArg, bin_cnt_x: int, bin_cnt_y: int):
        return self.ecc.feature_eval_map(
            path=path,
            bin_cnt_x=bin_cnt_x,
            bin_cnt_y=bin_cnt_y,
        )

    def feature_eval_summary(self, path: PathArg, grid_size: int):
        return self.ecc.feature_eval_summary(path=path, grid_size=grid_size)

    def feature_timing_eval_summary(self, path: PathArg):
        return self.ecc.feature_timing_eval_summary(path=path)

    def feature_net_eval(self, path: PathArg):
        return self.ecc.feature_net_eval(path=path)

    def feature_cong_map(self, step: str, dir: PathArg):
        return self.ecc.feature_cong_map(step=step, dir=dir)

    ########################################################################
    # reports api
    ########################################################################
    def report_wirelength(self, path: PathArg = ""):
        return self.ecc.report_wirelength(path=path)

    def report_summary(self, path: PathArg) -> bool:
        """
        generate step report
        """
        return self.ecc.report_db(path)

    def report_congestion(self, path: PathArg = ""):
        return self.ecc.report_congestion(path=path)

    def report_dangling_net(self, path: PathArg = ""):
        return self.ecc.report_dangling_net(path=path)

    def report_route(
        self,
        path: PathArg = "",
        net: str = "",
        *,
        summary: bool = True,
    ):
        return self.ecc.report_route(path=path, net=net, summary=summary)

    def report_place_distribution(self, prefixes: list[str] | None = None):
        if prefixes is None:
            prefixes = []
        return self.ecc.report_place_distribution(prefixes=prefixes)

    def report_prefixed_instance(
        self,
        prefix: str,
        level: int = 1,
        num_threshold: int = 1,
    ):
        return self.ecc.report_prefixed_instance(
            prefix=prefix,
            level=level,
            num_threshold=num_threshold,
        )

    def report_drc(self, path: PathArg):
        return self.ecc.report_drc(path=path)

    ########################################################################
    # CTS api
    ########################################################################
    def run_cts(self, config: PathArg, output: PathArg) -> bool:
        return self.ecc.run_cts(config, output)

    def cts_last_status(self) -> dict | None:
        """Return the latest CTS status when the native binding exposes it."""
        getter = getattr(self.ecc, "cts_last_status", None)
        status = getter() if callable(getter) else None
        return status if isinstance(status, dict) else None

    def report_cts(self, output: PathArg):
        return self.ecc.cts_report(output)

    def feature_cts_timing(self) -> dict:
        """Return post-optimization CTS FastSTA timing aggregates."""
        return self.ecc.cts_timing_feature()

    def clock_tree_graph(self) -> dict:
        """Return the committed CTS clock graph while its native context is alive."""
        return self.ecc.cts_clock_graph()

    def feature_cts_map(self, json_path: PathArg, map_grid_size=5):
        """
        generate cts map feature
        """
        return self.ecc.feature_cts_eval(json_path, map_grid_size)

    ########################################################################
    # DRC api
    ########################################################################
    def init_drc(
        self,
        output_dir: PathArg,
        thread_number: int | None = None,
        *,
        therad_number: int | None = None,
    ):
        """Init DRC config (``therad_number`` is a deprecated keyword alias)."""
        if therad_number is not None:
            if thread_number is not None:
                raise TypeError("init_drc() got both 'thread_number' and 'therad_number'")
            import warnings

            msg = "init_drc(therad_number=...) is deprecated; use thread_number"
            warnings.warn(msg, DeprecationWarning, stacklevel=2)
            thread_number = therad_number
        threads = resolve_thread_count(thread_number, default=128)
        return self.ecc.init_drc(temp_directory_path=output_dir, thread_number=threads)

    def run_drc(self) -> bool:
        """run drc check"""
        return self.ecc.run_drc()

    def destroy_drc(self) -> bool:
        """release drc resources"""
        return self.ecc.destroy_drc()

    ########################################################################
    # LVS api
    ########################################################################
    def init_lvs(self, output_dir: PathArg, thread_number: int | None = None):
        threads = resolve_thread_count(thread_number, default=128)
        return self.ecc.init_lvs(temp_directory_path=output_dir, thread_number=threads)

    def run_lvs(self):
        return self.ecc.run_lvs()

    def destroy_lvs(self):
        return self.ecc.destroy_lvs()

    ########################################################################
    # floorplan api
    ########################################################################
    def init_fp(self, config: PathArg):
        return self.ecc.init_fp(config=config)

    def run_simple_fp(self):
        return self.ecc.run_simple_fp()

    def run_macro_placement(self):
        return self.ecc.run_macro_placement()

    def run_fp(self):
        return self.ecc.run_fp()

    def destroy_fp(self):
        return self.ecc.destroy_fp()

    ########################################################################
    # placement api
    ########################################################################
    def feature_placement_map(self, json_path: PathArg, map_grid_size=5):
        """
        generate placement map feature
        """
        self.ecc.feature_pl_eval(json_path, map_grid_size)

    ########################################################################
    # iMJ api
    ########################################################################
    def init_mj(self, output_dir: PathArg) -> bool:
        return self.ecc.init_mj(config_dict={"-temp_directory_path": os.fspath(output_dir)})

    def run_filler(self, config: PathArg) -> bool:
        return self.ecc.insert_filler(config=config)

    def check_antenna(self, step_json: PathArg | None = None) -> bool:
        config_dict = {}
        if step_json:
            config_dict["-step_json"] = path_text(step_json)
        return self.ecc.check_antenna(config_dict=config_dict)

    def repair_antenna(
        self,
        step_json: PathArg | None = None,
        report_path: PathArg | None = None,
        diode: str = "",
    ) -> bool:
        config_dict = {}
        if step_json:
            config_dict["-step_json"] = path_text(step_json)
        if report_path:
            config_dict["-report_path"] = path_text(report_path)
        if diode:
            config_dict["-diode"] = diode
        return self.ecc.repair_antenna(config_dict=config_dict)

    ########################################################################
    # netlist ECO api
    ########################################################################
    def validate_buffer_insert(
        self, action: dict, instance_name: str, input_net: str, output_net: str
    ) -> dict:
        """Check names, connectivity and LEF/Liberty pins without editing IDB."""
        return self.ecc.validate_buffer_insert(action, instance_name, input_net, output_net)

    def net_pin_names(self, net_name: str) -> list[str]:
        """The pins a net carries, as ``inst/pin`` or ``PIN/pin``."""
        return list(self.ecc.net_pin_names(net_name))

    def connect_pin_to_net(self, inst_name: str, pin_name: str, net_name: str) -> bool:
        """Attach one instance pin to a net, moving it off its previous net."""
        return self.ecc.connect_pin_to_net(inst_name, pin_name, net_name)

    def disconnect_pin_from_net(self, inst_name: str, pin_name: str) -> bool:
        return self.ecc.disconnect_pin_from_net(inst_name, pin_name)

    def destroy_mj(self) -> bool:
        return self.ecc.destroy_mj()

    ########################################################################
    # routing api
    ########################################################################
    def run_ert(self, config: PathArg = "", config_dict: dict[str, str] | None = None):
        if config_dict is None:
            config_dict = {}
        return self.ecc.run_ert(config=config, config_dict=config_dict)

    def run_routing(self, config: PathArg) -> bool:
        from chipcompiler.tools.ecc.lifecycle import run_native_lifecycle

        return run_native_lifecycle(
            lambda: self.ecc.init_rt(config=config),
            self.ecc.run_rt,
            self.ecc.destroy_rt,
        )

    def close_routing(self):
        self.ecc.destroy_rt()

    # read route json file to ecc route data
    def feature_route_read(self, json_path: PathArg):
        self.ecc.feature_route_read(path=json_path)

    # read route def and save route data to json
    def feature_route(self, json_path: PathArg):
        self.ecc.feature_route(path=json_path)

    ########################################################################
    # RCX api
    ########################################################################
    def init_rcx(self, config: PathArg):
        return self.ecc.init_rcx(config=config)

    def run_rcx(self):
        return self.ecc.run_rcx()

    def destroy_rcx(self):
        destroy_rcx = getattr(self.ecc, "destroy_rcx", None)
        if destroy_rcx is None:
            return None
        return destroy_rcx()

    ########################################################################
    # power analysis api
    ########################################################################
    def init_pw(
        self,
        output_dir: PathArg,
        lib_paths: list[Path] | list[str] | None = None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        replay_geometry_dir: PathArg = "",
    ):
        if lib_paths is None:
            lib_paths = []
        if not ensure_liberty_loaded(self.ecc, lib_paths):
            return False
        self.ecc.sdc_init(sdc_path)
        if spef_path and not init_spef(self.ecc, spef_path):
            return False
        config = {"-temp_directory_path": os.fspath(output_dir)}
        if replay_geometry_dir:
            config["-replay_geometry_directory"] = os.fspath(replay_geometry_dir)
        return self.ecc.init_pw(config_dict=config)

    def run_pw(self, mode: str = "average", *, window_ns: float | None = None):
        return self.ecc.run_pw(mode, window_ns=window_ns)

    def destroy_pw(self):
        return self.ecc.destroy_pw()

    ########################################################################
    # EMIR api
    ########################################################################
    def init_emir(
        self,
        output_dir: PathArg,
        power: PathArg,
        technology_file_path: PathArg,
        ploc_file_path: PathArg,
        spef_path: PathArg = "",
        supply_ground_nets: dict[str, str] | None = None,
        *,
        allow_unmapped_pg_pins: bool = False,
    ):
        normalized_spef = os.fspath(spef_path)
        if normalized_spef and not init_spef(self.ecc, normalized_spef):
            raise RuntimeError("ECC EMIR SPEF initialization failed")
        return self.ecc.init_emir(
            power,
            temp_directory_path=output_dir,
            technology_file_path=technology_file_path,
            ploc_files=[ploc_file_path],
            supply_ground_nets={} if supply_ground_nets is None else supply_ground_nets,
            allow_unmapped_pg_pins=allow_unmapped_pg_pins,
        )

    def run_emir(self):
        return self.ecc.run_emir()

    def destroy_emir(self):
        return self.ecc.destroy_emir()

    ########################################################################
    # STA api
    ########################################################################
    def run_timing(
        self,
        config: PathArg = "",
        work_dir: PathArg = "",
        report_dir: PathArg = "",
        feature_dir: PathArg = "",
        lib_paths: list[Path] | list[str] | None = None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        output_modes: tuple[str, ...] = ("report", "structured"),
        max_paths_per_analysis: int = 20,
        max_paths: int = 1000,
        corner: str = "",
        min_lib_paths: list[str] | None = None,
        *,
        output_sdf: bool = True,
    ):
        if lib_paths is None:
            lib_paths = []
        modes = _normalize_sta_output_modes(output_modes)
        if not work_dir:
            raise ValueError("STA work_dir is required for artifact collection")
        if (
            isinstance(max_paths_per_analysis, bool)
            or not isinstance(max_paths_per_analysis, int)
            or max_paths_per_analysis <= 0
        ):
            raise ValueError("STA max_paths_per_analysis must be a positive integer")
        if isinstance(max_paths, bool) or not isinstance(max_paths, int) or max_paths <= 0:
            raise ValueError("STA max_paths must be a positive integer")
        if "report" in modes and not report_dir:
            raise ValueError("STA report_dir is required when report output is requested")
        if "structured" in modes and not feature_dir:
            raise ValueError("STA feature_dir is required when structured output is requested")

        discard_sta_run_outputs(work_dir, report_dir, feature_dir, modes)

        if not ensure_liberty_loaded(self.ecc, [*lib_paths, *(min_lib_paths or [])]):
            raise RuntimeError("Failed to load Liberty libraries for STA")
        self.ecc.sdc_init(sdc_path)
        if spef_path and not init_spef(self.ecc, spef_path):
            raise RuntimeError(f"Failed to load SPEF: {spef_path}")
        config_dict = {}
        if work_dir:
            config_dict["-temp_directory_path"] = os.fspath(work_dir)
        config_dict.update(
            {
                "-output_sdf": "1" if output_sdf else "0",
                "-output_timing_reports": "1" if "report" in modes else "0",
                "-output_timing_features": "1" if "structured" in modes else "0",
                "-timing_path_limit": str(max_paths_per_analysis),
                "-max_paths": str(max_paths),
            }
        )
        if corner:
            config_dict["-timing_corner"] = corner
        if (
            self.ecc.init_sta(
                config=config, config_dict=config_dict, min_lib_paths=min_lib_paths or []
            )
            is not True
        ):
            raise RuntimeError("STA initialization failed")
        try:
            self.ecc.run_sta()
        finally:
            self.ecc.destroy_sta()

        publish_sta_artifacts(
            work_dir=work_dir or "",
            report_dir=report_dir or "",
            feature_dir=feature_dir or "",
            modes=modes,
            output_sdf=output_sdf,
        )

    def write_abstract_lef(self, output_lef_path: PathArg):
        return self.ecc.write_abstract_lef(output_lef_path)

    def write_timing_model(
        self,
        output_lib_path: PathArg,
        analysis_mode: str = "max",
        config: PathArg = "",
        output_dir: PathArg = "",
        lib_paths: list[str] | None = None,
        sdc_path: PathArg = "",
        spef_path: PathArg = "",
        design_name: str = "",
        min_lib_paths: list[str] | None = None,
        output_min_lib_path: PathArg | None = None,
    ):
        output_lib_path = Path(output_lib_path or "")
        output_lib_path.parent.mkdir(parents=True, exist_ok=True)

        if lib_paths is None:
            lib_paths = []

        analysis_mode = analysis_mode.lower()
        if not design_name:
            design_name = output_lib_path.stem
            from chipcompiler.data.types import StepEnum

            harden_suffix = f"_{StepEnum.HARDEN.value}"
            if design_name.endswith(harden_suffix):
                design_name = design_name[: -len(harden_suffix)]

        sta_output_dir = Path(output_dir) if output_dir else output_lib_path.parent
        if not ensure_liberty_loaded(self.ecc, [*lib_paths, *(min_lib_paths or [])]):
            raise RuntimeError("Failed to load Liberty libraries for timing model")
        self.ecc.sdc_init(sdc_path)
        if spef_path and not init_spef(self.ecc, spef_path):
            raise RuntimeError(f"Failed to load SPEF: {spef_path}")
        config_dict = {"-temp_directory_path": os.fspath(sta_output_dir), "-output_sdf": "0"}
        if (
            self.ecc.init_sta(
                config=config, config_dict=config_dict, min_lib_paths=min_lib_paths or []
            )
            is not True
        ):
            raise RuntimeError("timing model initialization failed")
        try:
            self.ecc.extract_lib()
        finally:
            self.ecc.destroy_sta()

        outputs = {analysis_mode: output_lib_path}
        if output_min_lib_path is not None:
            outputs["min"] = Path(output_min_lib_path)
        sources = {
            mode: sta_output_dir / "timing_characterizer" / f"{design_name}_{mode}.lib"
            for mode in outputs
        }
        for source in sources.values():
            if not source.is_file() or source.stat().st_size == 0:
                raise RuntimeError(f"Timing model is missing or empty: {source}")
        for mode, destination in outputs.items():
            destination.parent.mkdir(parents=True, exist_ok=True)
            if sources[mode].resolve() != destination.resolve():
                move_file_atomic(sources[mode], destination)
