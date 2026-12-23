"""The EMIR IO model must never span a missing piece of metal."""

from pathlib import Path

import pytest

from chipcompiler.tools.ecc.io_rails import extract_rails

RailInputs = tuple[Path, Path, Path]


@pytest.fixture
def rail_inputs(tmp_path: Path) -> RailInputs:
    db = pytest.importorskip("klayout.db")
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("TOP")
    layer = layout.layer(4, 1)
    top.shapes(layout.layer(1, 0)).insert(db.Box(0, 0, 100000, 100000))
    # The first pad rail continues across two abutting cells, then a one-DBU
    # break. The rest of the metal must not be used to connect remote loads.
    pad = layout.create_cell("PAD")
    pad.shapes(layer).insert(db.Box(0, 1000, 20000, 3000))
    for x in (30000, 50000, 70001):
        top.insert(db.CellInstArray(pad.cell_index(), db.Trans(x, 0)))
    top.shapes(layer).insert(db.Box(2000, 20000, 4000, 80000))
    gds = tmp_path / "top.gds"
    layout.write(str(gds))
    mapping = tmp_path / "layers"
    mapping.write_text("M4 drawing 4 1\nM4 label 4 2\n")
    ploc = tmp_path / "power.ploc"
    ploc.write_text(
        "*PLOC\n# pads\nsupply:rail 45 2 M4 IOVDD\n"
        "return:rail 3 62 M4 IOVSS # left\nmesh 45 50 M1 VDD\n"
    )
    return gds, mapping, ploc


def test_extracts_only_requested_full_width_runs(rail_inputs: RailInputs):
    boxes = extract_rails(*rail_inputs, {"IOVDD": 2, "IOVSS": 2})
    assert set(boxes) == {"supply:rail", "return:rail"}
    assert boxes["supply:rail"] == pytest.approx([30, 1, 70, 3])
    assert boxes["return:rail"] == pytest.approx([2, 20, 4, 80])


@pytest.mark.parametrize(
    ("widths", "reason"),
    [
        ({"UNKNOWN": 2}, "Missing IO rail PLOC"),
        ({"IOVDD": 2.002}, "full-width"),
        ({"IOVDD": 0}, "positive widths"),
        ({"IOVDD": 1.0001}, "off the GDS grid"),
        ({"IOVDD": True}, "positive widths"),
        ({"IOVDD": float("nan")}, "positive widths"),
    ],
)
def test_rejects_invalid_sources_and_widths(rail_inputs: RailInputs, widths, reason):
    with pytest.raises(ValueError, match=reason):
        extract_rails(*rail_inputs, widths)


def test_rejects_ambiguous_gds_layer(rail_inputs: RailInputs):
    _, mapping, _ = rail_inputs
    mapping.write_text("M4 drawing 4 1\nM4 drawing 5 1\n")
    with pytest.raises(ValueError, match="one GDS drawing layer"):
        extract_rails(*rail_inputs, {"IOVDD": 2})


@pytest.mark.parametrize("connected", [True, False])
def test_core_pad_requires_local_cut_to_the_same_terminal(tmp_path, connected):
    db = pytest.importorskip("klayout.db")
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("TOP")
    top.shapes(layout.layer(10, 0)).insert(db.Box(0, 0, 100000, 100000))
    top.shapes(layout.layer(1, 1)).insert(db.Box(49000, 1000, 51000, 8000))
    top.shapes(layout.layer(2, 1)).insert(db.Box(30000, 1000, 70000, 3000))
    x = 50000 if connected else 40000
    top.shapes(layout.layer(3, 1)).insert(db.Box(x - 100, 1900, x + 100, 2100))
    gds = tmp_path / "top.gds"
    layout.write(str(gds))
    mapping = tmp_path / "layers"
    mapping.write_text("MET1 drawing 1 1\nMET2 drawing 2 1\nVIA1 drawing 3 1\n")
    ploc = tmp_path / "power.ploc"
    ploc.write_text("pad 50 7 MET1 VDD\npad:rail 50 2 MET2 VDD\nmesh 51 51 MET2 VDD\n")
    if connected:
        assert extract_rails(gds, mapping, ploc, {"VDD": 2}) == {"pad:rail": [30, 1, 70, 3]}
    else:
        with pytest.raises(ValueError, match="disconnected"):
            extract_rails(gds, mapping, ploc, {"VDD": 2})
