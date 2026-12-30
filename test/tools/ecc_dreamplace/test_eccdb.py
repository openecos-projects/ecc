import gzip
import json

import numpy as np
import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc_dreamplace import runner


@pytest.fixture
def native_database(tmp_path):
    eccdb = pytest.importorskip("ecc_tools_bin.ecc_py").eccdb
    if not hasattr(eccdb, "PlaceSession"):
        pytest.skip("requires the WP-12 native placement binding")
    lef = tmp_path / "test.lef"
    lef.write_text(
        """VERSION 5.8 ;
BUSBITCHARS "[]" ;
DIVIDERCHAR "/" ;
UNITS DATABASE MICRONS 1000 ; END UNITS
MANUFACTURINGGRID 0.001 ;
LAYER M1
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  PITCH 0.2 ;
  WIDTH 0.1 ;
  SPACING 0.1 ;
  AREA 0.01 ;
END M1
LAYER V1
  TYPE CUT ;
  SPACING 0.1 ;
END V1
LAYER M2
  TYPE ROUTING ;
  DIRECTION VERTICAL ;
  PITCH 0.2 ;
  WIDTH 0.1 ;
  SPACING 0.1 ;
  AREA 0.01 ;
END M2
VIA VIA12 DEFAULT
  LAYER M1 ; RECT -0.08 -0.08 0.08 0.08 ;
  LAYER V1 ; RECT -0.04 -0.04 0.04 0.04 ;
  LAYER M2 ; RECT -0.08 -0.08 0.08 0.08 ;
END VIA12
SITE CORE
  CLASS CORE ;
  SIZE 0.2 BY 0.4 ;
END CORE
MACRO BUF1
  CLASS CORE ;
  SIZE 0.4 BY 0.4 ;
  SITE CORE ;
  PIN A
    DIRECTION INPUT ;
    PORT LAYER M1 ; RECT 0.0 0.0 0.1 0.1 ; END
  END A
  PIN Y
    DIRECTION OUTPUT ;
    PORT LAYER M1 ; RECT 0.2 0.2 0.3 0.3 ; END
  END Y
END BUF1
END LIBRARY
"""
    )
    deffile = tmp_path / "test.def"
    deffile.write_text(
        """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN native_place_test ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 12000 12000 ) ;
ROW ROW0 CORE 0 0 N DO 60 BY 1 STEP 200 0 ;
TRACKS Y 100 DO 60 STEP 200 LAYER M1 ;
TRACKS X 100 DO 60 STEP 200 LAYER M2 ;
COMPONENTS 2 ;
- driver BUF1 + PLACED ( 400 400 ) N ;
- sink BUF1 + PLACED ( 8800 8800 ) N ;
END COMPONENTS
PINS 0 ;
END PINS
NETS 1 ;
- signal ( driver Y ) ( sink A ) + USE SIGNAL ;
END NETS
END DESIGN
"""
    )
    return eccdb, eccdb.open_lef_def([lef], deffile)


def test_dreamplace_tensor_owns_mutable_storage(native_database, dreamplace_default_config):
    torch = pytest.importorskip("torch")
    from dreamplace.macroPlaceDB import MacroPlaceDB
    from dreamplace.ops.placeio_eccdb.place_io import EccdbPlaceIOBackend
    from dreamplace.Params import Params

    _, database = native_database
    params = Params()
    params.fromJson(
        {**dreamplace_default_config, "place_io_engine": "eccdb", "dtype": "float32", "with_sta": 0}
    )
    placedb = MacroPlaceDB(database)
    placedb.setup_rawdb(params)
    placedb.initialize_from_rawdb(placedb.pydb, params)

    assert isinstance(placedb.rawdb, EccdbPlaceIOBackend)
    session = placedb.rawdb.session
    table = session.physical_table()
    tensor = torch.from_numpy(placedb.node_x)
    assert tensor.tolist() == table.node_x.tolist()
    assert not table.node_x.flags.writeable
    assert tensor.data_ptr() != table.node_x.ctypes.data
    original = table.node_x.copy()
    tensor.add_(10)
    np.testing.assert_array_equal(table.node_x, original)

    transferred = tensor.clone()
    session.apply_placement(np.array([200, 400]), np.array([0, 0]))
    assert session.physical_table().node_x.tolist() == [200, 400]
    assert torch.equal(tensor, transferred)


def test_rejected_sizing_and_buffering_preserve_native_revision(native_database, tmp_path):
    eccdb, database = native_database
    lib = tmp_path / "buf.lib"
    lib.write_text(
        'library(test) { delay_model : table_lookup; time_unit : "1ns"; '
        "capacitive_load_unit (1, pf); cell(BUF1) { pin(A) { direction : input; } "
        'pin(Y) { direction : output; function : "A"; } } }'
    )
    session = eccdb.PlaceSession(database, {"liberty_paths": [str(lib)]})
    revision = database.revision
    before = database.info()
    with pytest.raises(ValueError, match="unknown sizing master"):
        session.apply_sizing([0, 1], ["BUF1", "unknown"])
    row = {
        "action_id": "parent",
        "source_net": "signal",
        "instance_name": "inserted",
        "net_name": "downstream",
        "master": "BUF1",
        "input_pin": "A",
        "output_pin": "Y",
        "sink_pins": ["sink:A"],
        "x": 200,
        "y": 0,
    }
    actions = [
        row,
        {**row, "action_id": "sibling", "instance_name": "inserted2", "net_name": "branch2"},
    ]
    with pytest.raises(ValueError, match="overlap"):
        session.apply_buffer_actions(actions, session.buffer_action_digest(actions))
    assert database.revision == revision
    for key in ("instances", "nets", "instance_terms"):
        assert database.info()[key] == before[key]
    assert session.physical_table().flat_net2pin_map.tolist() == [0, 1]


def test_native_early_routing_leaves_no_csv(native_database, tmp_path, monkeypatch):
    eccdb, database = native_database
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    session = eccdb.PlaceSession(database)
    revision = database.revision
    grid = session.compute_egr_congestion(8, 4, "sum", "egr2D", "low")
    assert grid.shape == (4, 8)
    assert grid.dtype == np.float32
    assert np.isfinite(grid).all()
    assert grid.max() > 0
    assert list(tmp_path.rglob("*.csv")) == []
    assert database.revision == revision


def test_runner_saves_the_live_database_without_legacy_reload(
    native_database, tmp_path, monkeypatch, thumbnail_renderer
):
    thumbnail_renderer()
    eccdb, database = native_database
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="native_place_test"))
    step = build_step(workspace, "placement", None, None, tool="dreamplace")
    build_step_space(step)

    def forbidden(*args, **kwargs):
        pytest.fail("EccDB placement must retain the input database")

    def run_placement(module):
        assert module.ecc_module.eccdb_database is database
        session = eccdb.PlaceSession(database)
        assert session.apply_placement(np.array([200, 400]), np.array([0, 0])) == 2
        return True

    def eval_map(module, path):
        assert module.eccdb_database is database
        path.write_text(json.dumps(database.placement_eval()))
        return True

    # The two-layer fixture only supports 2D early routing. This test exercises
    # publication from the live database after the placement module mutates it.
    monkeypatch.setattr(EccDbModule, "feature_eval_map", eval_map)
    monkeypatch.setattr(runner.ecc_runner, "create_db_engine", forbidden)
    monkeypatch.setattr(runner, "run_analysis", lambda **kwargs: None)
    monkeypatch.setattr(runner.DreamplaceModule, "run_placement", run_placement)

    assert runner.run_placement(workspace, step, database)
    assert step.output.def_ is not None
    assert step.output.verilog is not None
    assert "PLACED ( 200 0 ) N" in gzip.decompress(step.output.def_.read_bytes()).decode()
    assert "BUF1 driver" in gzip.decompress(step.output.verilog.read_bytes()).decode()
    assert step.feature.db is not None and step.feature.db.is_file()
    assert step.feature.map is not None and step.feature.map.is_file()
    bundle = eccdb.Database.open_binary(step.output.db)
    assert bundle.report_summary() == database.report_summary()
    assert step.output.image is not None and step.output.image.is_file()
    assert step.output.geometry_manifest is None
