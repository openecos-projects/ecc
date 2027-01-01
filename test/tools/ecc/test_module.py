#!/usr/bin/env python

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.tools.ecc.module import ECCToolsModule

ecc_py = importlib.import_module("ecc_tools_bin.ecc_py")


class FakeEcc:
    def __init__(self):
        self.calls = []
        self.generated_timing_lib_name = "gcd_max.lib"
        self.generated_timing_lib_contents = "library (gcd_max) {}\n"

    def init_rcx(self, **kwargs):
        self.calls.append(kwargs)
        return True

    def db_init(self, **kwargs):
        self.calls.append(("db_init", kwargs))
        return True

    def tech_lef_init(self, tech_lef_path):
        self.calls.append(("tech_lef_init", tech_lef_path))
        return True

    def lef_init(self, **kwargs):
        self.calls.append(("lef_init", kwargs))
        return True

    def init_sta(self, **kwargs):
        self.calls.append(("init_sta", kwargs))
        return True

    def cts_timing_feature(self):
        self.calls.append(("cts_timing_feature", (), {}))
        return {
            "schema_version": 1,
            "analysis_stage": "cts_fast_sta_post_optimization",
            "availability": "unavailable",
            "clock_count": 0,
            "clocks": [],
        }

    def cts_clock_graph(self):
        self.calls.append(("cts_clock_graph", (), {}))
        return {"timing_source": "cts_fast_sta", "clocks": [{"name": "clk"}]}

    def read_liberty(self, lib_paths):
        self.calls.append(("read_liberty", lib_paths))
        return True

    def read_sdc(self, sdc_path):
        self.calls.append(("read_sdc", sdc_path))
        return True

    def idb_init(self, config_path):
        self.calls.append(("idb_init", config_path))
        return True

    def gds_save(self, *, gds_name, layer_map_path):
        self.calls.append(
            (
                "gds_save",
                (),
                {"gds_name": gds_name, "layer_map_path": layer_map_path},
            )
        )
        return True

    def extract_lib(self):
        self.calls.append(("extract_lib", (), {}))
        for call in reversed(self.calls):
            if len(call) != 2:
                continue
            call_name, payload = call
            if call_name != "init_sta":
                continue
            temp_dir = payload.get("config_dict", {}).get("-temp_directory_path")
            if not temp_dir:
                return True
            lib_path = Path(temp_dir) / "timing_characterizer" / self.generated_timing_lib_name
            lib_path.parent.mkdir(parents=True, exist_ok=True)
            lib_path.write_text(self.generated_timing_lib_contents, encoding="utf-8")
            return True
        return True

    def __getattr__(self, name):
        if not hasattr(ecc_py, name):
            raise AttributeError(f"ecc_tools_bin.ecc_py has no attribute {name!r}")

        def record_call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return True

        return record_call


def test_ecc_tools_module_imports_installed_native_extension():
    module = ECCToolsModule()
    assert module.get_ecc() is not None


def test_close_resets_native_data_without_flow_exit():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    module.close()

    assert module.ecc.calls == [("reset_data", (), {})]


def test_init_rcx_uses_configured_process_inputs():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert module.init_rcx(config="/tmp/rcx_ecc.json") is True

    assert module.ecc.calls == [{"config": "/tmp/rcx_ecc.json"}]


def test_run_simple_fp_calls_native_api():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert module.run_simple_fp() is True

    assert module.ecc.calls == [("run_simple_fp", (), {})]


def test_place_instance_forwards_legacy_defaults():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert (
        module.place_instance(
            inst_name="u_sram_0",
            llx=100000,
            lly=200000,
            orient="N",
            cellmaster="SRAM_1RW",
            source="DIST",
        )
        is True
    )

    assert module.ecc.calls == [
        (
            "place_instance",
            (),
            {
                "inst_name": "u_sram_0",
                "llx": 100000,
                "lly": 200000,
                "orient": "N",
                "cellmaster": "SRAM_1RW",
                "source": "DIST",
            },
        ),
    ]


def test_place_instance_forwards_gui_controls_and_failure():
    module = ECCToolsModule.__new__(ECCToolsModule)
    calls = []
    module.ecc = SimpleNamespace(place_instance=lambda **kwargs: calls.append(kwargs) or False)

    assert (
        module.place_instance(
            inst_name="u_sram_0",
            llx=110000,
            lly=210000,
            orient="",
            cellmaster="",
            placement_status="preserve",
            create_if_missing=False,
        )
        is False
    )

    assert calls == [
        {
            "inst_name": "u_sram_0",
            "llx": 110000,
            "lly": 210000,
            "orient": "",
            "cellmaster": "",
            "source": "",
            "placement_status": "preserve",
            "create_if_missing": False,
        },
    ]


def test_geometry_snapshot_save_passes_output_directory():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert module.geometry_snapshot_save(Path("/tmp/geometry")) is True

    assert module.ecc.calls == [
        ("geometry_snapshot_save", (), {"output_dir": Path("/tmp/geometry")}),
    ]


def test_geometry_snapshot_save_includes_drc_only_when_requested():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert module.geometry_snapshot_save(Path("/tmp/geometry"), include_drc=True) is True

    assert module.ecc.calls == [
        ("geometry_snapshot_save", (), {"output_dir": Path("/tmp/geometry"), "include_drc": True}),
    ]


def test_geometry_snapshot_save_passes_thumbnail_path():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()
    module.ecc.thumbnail_save = None  # Legacy binding renders the preview inside snapshot export.

    assert (
        module.geometry_snapshot_save(
            Path("/tmp/geometry"), thumbnail_path=Path("/tmp/geometry.png")
        )
        is True
    )

    assert module.ecc.calls == [
        (
            "geometry_snapshot_save",
            (),
            {"output_dir": Path("/tmp/geometry"), "thumbnail_path": Path("/tmp/geometry.png")},
        ),
    ]


def test_geometry_snapshot_save_forwards_clock_graph_and_stage():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()
    graph = {"timing_source": "cts_fast_sta", "clocks": []}

    assert (
        module.geometry_snapshot_save(
            Path("/tmp/geometry"), clock_tree_stage="cts", clock_tree_graph=graph
        )
        is True
    )

    assert module.ecc.calls == [
        (
            "geometry_snapshot_save",
            (),
            {
                "output_dir": Path("/tmp/geometry"),
                "clock_tree_stage": "cts",
                "clock_tree_graph": graph,
            },
        ),
    ]


def test_clock_tree_graph_forwards_native_committed_graph():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    graph = module.clock_tree_graph()

    assert graph == {"timing_source": "cts_fast_sta", "clocks": [{"name": "clk"}]}
    assert ("cts_clock_graph", (), {}) in module.ecc.calls


def test_cts_last_status_forwards_native_status_when_supported():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = SimpleNamespace()
    assert module.cts_last_status() is None

    status = {"code": "no_op", "message": "No clocks"}
    module.ecc = SimpleNamespace(cts_last_status=lambda: status)
    assert module.cts_last_status() is status


def test_geometry_edit_session_wrappers_forward_instance_name():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    assert module.initialize_geometry_session() is True
    assert module.sync_instance_geometry("u_sram_0") is True
    assert module.geometry_session_snapshot_save(Path("/tmp/session-geometry")) is True
    assert module.reset_geometry_session() is True

    assert module.ecc.calls == [
        ("initialize_geometry_session", (), {}),
        ("sync_instance_geometry", (), {"inst_name": "u_sram_0"}),
        (
            "geometry_session_snapshot_save",
            (),
            {"output_dir": Path("/tmp/session-geometry")},
        ),
        ("reset_geometry_session", (), {}),
    ]


def test_ecc_binding_wrappers_forward_path_arguments():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    module.init_config(
        db_config=Path("/ws/config/db.json"),
        output_dir=Path("/ws/output"),
        feature_dir=Path("/ws/feature"),
    )
    module.update_step_paths(
        output_dir=Path("/ws/output"),
        feature_dir=Path("/ws/feature"),
    )
    module.init_techlef(Path("/pdk/tech.lef"))
    module.init_lefs([Path("/pdk/std.lef")])
    module.idb_init(Path("/ws/config/db.json"))
    module.update_sta_data_config(
        db_config=Path("/ws/config/db.json"),
        output_dir=Path("/ws/out"),
        lib_paths=["/pdk/lib.lib"],
        sdc_path=Path("/ws/design.sdc"),
    )

    assert module.ecc.calls == [
        (
            "db_init",
            {
                "config_path": Path("/ws/config/db.json"),
                "output_path": Path("/ws/output"),
                "feature_path": Path("/ws/feature"),
            },
        ),
        (
            "db_init",
            {
                "output_path": Path("/ws/output"),
                "feature_path": Path("/ws/feature"),
            },
        ),
        ("tech_lef_init", Path("/pdk/tech.lef")),
        ("lef_init", {"lef_paths": [Path("/pdk/std.lef")]}),
        ("idb_init", Path("/ws/config/db.json")),
        (
            "db_init",
            {
                "config_path": Path("/ws/config/db.json"),
                "output_path": Path("/ws/out"),
                "lib_paths": [Path("/pdk/lib.lib")],
                "sdc_path": Path("/ws/design.sdc"),
            },
        ),
    ]


def test_ecc_runtime_wrappers_forward_path_arguments(tmp_path):
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()
    timing_output = tmp_path / "output" / "gcd.lib"
    timing_work_dir = tmp_path / "sta"

    assert module.read_def(Path("/ws/input.def")) is True
    assert module.read_verilog(Path("/ws/input.v"), "gcd") is True
    assert module.read_lvs_verilog(Path("/ws/input_lvs.v"), "gcd") is True
    module.def_save(Path("/ws/output/gcd.def.gz"))
    module.gds_save(
        Path("/ws/output/gcd.gds.gz"),
        Path("/pdk/ics55.layermap"),
    )
    assert module.tcl_save(Path("/ws/script/out.tcl")) is True
    module.verilog_save(Path("/ws/output/gcd.v.gz"))
    module.json_save(Path("/ws/output/gcd.json"))
    module.save_data(Path("/ws/output/db"))
    module.load_data(Path("/ws/input/db"))
    assert module.feature_sammry(Path("/ws/feature/db.json")) is True
    assert module.feature_step("placement", Path("/ws/feature/step.json")) is True
    module.feature_eval_map(Path("/ws/feature/eval.json"), 4, 4)
    module.feature_eval_summary(Path("/ws/feature/eval_summary.json"), 8)
    module.feature_timing_eval_summary(Path("/ws/feature/timing.json"))
    module.feature_net_eval(Path("/ws/feature/net.json"))
    module.feature_cong_map("routing", Path("/ws/feature/cong"))
    module.report_wirelength(Path("/ws/report/wire.rpt"))
    module.report_summary(Path("/ws/report/db.rpt"))
    module.report_congestion(Path("/ws/report/cong.rpt"))
    module.report_dangling_net(Path("/ws/report/dangling.rpt"))
    module.report_route(path=Path("/ws/report/routing.rpt"))
    module.report_drc(Path("/ws/report/drc.rpt"))
    module.run_cts(Path("/ws/config/cts.json"), Path("/ws/data/cts"))
    assert module.report_cts(Path("/ws/report/cts")) is True
    module.feature_cts_timing()
    assert module.feature_cts_map(Path("/ws/feature/cts_map.json")) is True
    module.init_drc(Path("/ws/data/drc"))
    module.run_drc()
    module.destroy_drc()
    module.feature_placement_map(Path("/ws/feature/placement.map.json"))
    module.init_mj(Path("/ws/data/mj"))
    module.run_filler(Path("/ws/config/filler.json"))
    module.destroy_mj()
    module.run_routing(Path("/ws/config/route.json"))
    module.feature_route_read(Path("/ws/feature/route_read.json"))
    module.feature_route(Path("/ws/feature/route.json"))
    module.write_abstract_lef(Path("/ws/output/abstract.lef"))
    module.write_timing_model(
        timing_output,
        config=Path("/ws/config/sta_ecc.json"),
        output_dir=timing_work_dir,
        lib_paths=["/pdk/lib.lib"],
        sdc_path=Path("/ws/design.sdc"),
        spef_path=Path("/ws/design.spef"),
        design_name="gcd",
    )
    module.init_lvs(Path("/ws/data/lvs"))
    module.run_lvs()
    module.destroy_lvs()

    assert (
        "gds_save",
        (),
        {
            "gds_name": Path("/ws/output/gcd.gds.gz"),
            "layer_map_path": Path("/pdk/ics55.layermap"),
        },
    ) in module.ecc.calls
    assert timing_output.read_text(encoding="utf-8") == module.ecc.generated_timing_lib_contents
    assert [
        call[0]
        for call in module.ecc.calls
        if call[0]
        in {
            "lib_init",
            "sdc_init",
            "spef_init",
            "init_sta",
            "extract_lib",
            "destroy_sta",
        }
    ] == ["lib_init", "sdc_init", "spef_init", "init_sta", "extract_lib", "destroy_sta"]


def test_gds_save_requires_layer_map():
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()

    with pytest.raises(ValueError, match="set pdk.mapping_file"):
        module.gds_save(Path("/ws/output/gcd.gds.gz"), "")

    assert module.ecc.calls == []


def test_timing_model_infers_the_design_from_the_harden_output_name(tmp_path):
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = FakeEcc()
    timing_work_dir = tmp_path / "sta"
    # A second characterization output makes the single-candidate fallback ambiguous.
    other = timing_work_dir / "timing_characterizer" / "other_max.lib"
    other.parent.mkdir(parents=True)
    other.write_text("library (other_max) {}\n", encoding="utf-8")
    timing_output = tmp_path / "output" / "gcd_harden.lib"

    module.write_timing_model(timing_output, output_dir=timing_work_dir)

    assert timing_output.read_text(encoding="utf-8") == module.ecc.generated_timing_lib_contents


class _ThreadEcc:
    def __init__(self):
        self.calls = []

    def init_drc(self, **kwargs):
        self.calls.append(("drc", kwargs))

    def init_lvs(self, **kwargs):
        self.calls.append(("lvs", kwargs))


class TestDrcAndLvsThreadCount:
    def _module_with_recorder(self):
        module = ECCToolsModule()
        module.ecc = _ThreadEcc()
        return module

    def test_budget_and_explicit_thread_number_across_drc_and_lvs(self, monkeypatch):
        monkeypatch.setenv("ECC_THREADS", "6")
        module = self._module_with_recorder()

        module.init_drc(Path("/ws/data/drc"))
        module.init_lvs(Path("/ws/data/lvs"))
        module.init_drc(Path("/ws/data/drc"), thread_number=2)
        module.init_lvs(Path("/ws/data/lvs"), thread_number=3)

        assert [call[1]["thread_number"] for call in module.ecc.calls] == [6, 6, 2, 3]

    def test_legacy_therad_number_keyword_warns_and_rejects_duplicate(self):
        module = self._module_with_recorder()
        with pytest.warns(DeprecationWarning, match="thread_number"):
            module.init_drc(Path("/ws/data/drc"), therad_number=9)
        assert module.ecc.calls[-1][1]["thread_number"] == 9

        with pytest.raises(TypeError, match="therad_number"):
            module.init_drc(Path("/ws/data/drc"), thread_number=4, therad_number=9)

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_non_positive_or_bool_thread_number_raises(self, bad):
        module = self._module_with_recorder()
        with pytest.raises(ValueError, match="positive integer"):
            module.init_drc(Path("/ws/data/drc"), thread_number=bad)
        with pytest.raises(ValueError, match="positive integer"):
            module.init_lvs(Path("/ws/data/lvs"), thread_number=bad)
