import json
import os
import time
from threading import Event
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.ecc.execution import parallel as sta
from chipcompiler.utility.log import Logger
from chipcompiler.utility.path import require_path
from test.flow_fixture import bind_design_producer


@pytest.mark.parametrize("source_mode", ["direct", "direct_probe", "fallback", "live"])
def test_parallel_sta_dispatches_bundle_and_publishes_layout(tmp_path, monkeypatch, source_mode):
    monkeypatch.delenv("ECOS_CHIP_VIEWER_BIN", raising=False)
    monkeypatch.delenv("ECOS_ELECTRON_RESOURCES_PATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    workspace = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd"), pdk=PDK(name="ics55", version="v2")
    )
    direct = source_mode.startswith("direct")
    if direct:
        workspace.logger = Logger(log_dir=tmp_path)
        workspace.__dict__["_ecc_cancel_event"] = Event()
    config = tmp_path / "sta.json"
    sdc = workspace.pdk.sdc = tmp_path / "gcd.sdc"
    spef = tmp_path / "gcd.spef"
    liberty = tmp_path / "typ.lib"
    for path in (config, sdc, spef, liberty):
        path.touch()

    source = tmp_path / "routing_ecc" / "output"
    source.mkdir(parents=True)
    bundle = source / "design.edb"
    input_def = source / "gcd.def.gz"
    input_verilog = source / "gcd.v.gz"
    image = source / "thumbnail.png"
    for path in (input_def, input_verilog):
        path.write_bytes(path.name.encode())
    lef = source / "tech.lef"
    lef.write_text("VERSION 5.8 ;\nUNITS\n DATABASE MICRONS 1000 ;\nEND UNITS\nEND LIBRARY\n")
    def_file = source / "gcd.def"
    def_file.write_text(
        "VERSION 5.8 ;\nDESIGN gcd ;\nUNITS DISTANCE MICRONS 1000 ;\n"
        "DIEAREA ( 0 0 ) ( 1000 1000 ) ;\nEND DESIGN\n"
    )
    database = database_type().open_lef_def([lef], def_file)
    if source_mode != "fallback":
        database.write_binary(bundle, codec="zlib")
    image.write_bytes(image.name.encode())
    (source.parent / "subflow.json").touch()
    if source_mode == "live":
        database.netlist.create_net("live")
    step = build_step(
        workspace, "sta", input_def, input_verilog, bundle if bundle.is_file() else None
    )
    build_step_space(step)
    prepare = Mock(wraps=sta.prepare_loaded_context)
    monkeypatch.setattr(sta, "prepare_loaded_context", prepare)
    expected_sdc = None
    if direct:
        bind_design_producer(step, DesignFiles(db=bundle, def_=input_def, verilog=input_verilog))
        workspace.pdk.sdc = None
        workspace.parameters.data.update(clock="clk", frequency_max=100)
        generate_timing_scripts(workspace, has_io_cells=False)
        scenario = require_path(runner.step_tcl_path(workspace, step), "STA scenario Tcl")
        expected_sdc = scenario.read_bytes()
        generate_timing_scripts(workspace, has_io_cells=True)
        assert scenario.read_bytes() != expected_sdc
        if source_mode == "direct":
            feature = source.parent / "feature"
            feature.mkdir()
            summary = feature / "routing.db.json"
            summary.write_text(json.dumps(database.report_summary()))
            published = (source.parent / "rsp.json").stat().st_mtime_ns
            os.utime(summary, ns=(published, published))
    data_dir = require_path(step.data.dir, "STA data directory")
    case = dict(
        corner="TYP",
        temperature=25,
        rcx_corner="TYPICAL",
        liberty_files=[liberty],
        spef_file=spef,
    )
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: [case])
    monkeypatch.setattr(runner, "_workspace_sta_config_path", lambda _: str(config))
    monkeypatch.setattr(runner, "run_analysis", lambda **_: None)
    origin = EccDbModule(database)
    create = Mock(return_value=origin)
    monkeypatch.setattr(runner, "create_db_engine", create)
    save = Mock(wraps=origin.save_data)
    monkeypatch.setattr(origin, "save_data", save)
    capture = tmp_path / "capture"
    capture.mkdir()
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_SHARED_GEOMETRY", "1")
    monkeypatch.setenv("ECC_REPLAY_START_NS", str(time.monotonic_ns()))

    run_pool = sta.run_corner_pool

    def run(spec, handler, jobs, workers, check, *, initial_memory_mb=0.0):
        if handler is not sta.run_timing_corner:
            assert not spec.netlist_only
            if handler.func is sta._export_timing_summary:
                assert source_mode == "direct_probe"
            return run_pool(spec, handler, jobs, workers, check)
        assert workers == 2
        assert prepare.call_count == int(direct)
        [job] = jobs
        path = spec.bundle_path
        if source_mode == "fallback":
            assert path is None and spec.def_path == str(input_def)
            create.assert_called_once_with(workspace=workspace, step=step)
            save.assert_not_called()
            assert initial_memory_mb == 0
            return
        assert spec.netlist_only and path is not None
        toc = sta._validate_sta_bundle(path)
        assert (
            initial_memory_mb == sum(toc.chunks[k].raw_bytes for k in sta._STA_CHUNKS) * 4 / 1024**2
        )
        create.assert_not_called()
        if direct:
            assert job.sdc_path.read_bytes() == expected_sdc
            save.assert_not_called()
            assert path == bundle
            assert not list(data_dir.glob("ecc-sta-*/design.edb"))
        else:
            save.assert_called_once_with(path, codec="none")
            assert path.is_file() and path.name == "design.edb"
            assert origin.eccdb_database is database
            view = database_type().open_binary(path, load_mask="netlist_only")
            assert view.netlist.find_net_id("live") is not None

    monkeypatch.setattr(sta, "run_corner_pool", run)
    module = origin if source_mode == "live" else None
    assert runner.run_parallel_sta(workspace, step, module, 2)
    assert not list(data_dir.glob("ecc-sta-*"))
    assert require_path(step.feature.db, "DB feature").is_file()
    assert require_path(step.report.db, "DB report").is_file()
    outputs = (
        require_path(step.output.db, "output bundle"),
        require_path(step.output.def_, "output DEF"),
        require_path(step.output.verilog, "output Verilog"),
    )
    preview = require_path(step.output.image, "output thumbnail")
    assert preview.is_file() == direct
    assert all(path.is_file() for path in outputs)
    assert json.loads((capture / "native-input.json").read_text())["objects"] == {}
    assert json.loads((capture / "native-final.json").read_text())["objects"] == {}
    if direct:
        save.assert_not_called()
        assert [path.read_bytes() for path in (*outputs, preview)] == [
            path.read_bytes() for path in (bundle, input_def, input_verilog, image)
        ]
    else:
        assert save.call_count == (2 if source_mode == "live" else 1)
