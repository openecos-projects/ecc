from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest

eccdb = import_module("ecc_tools_bin.ecc_py").eccdb
db = pytest.importorskip("klayout.db")

from chipcompiler.data import (  # noqa: E402
    EccOutput,
    EccStep,
    StepEnum,
    Workspace,
)
from chipcompiler.data.pdk import PDK  # noqa: E402
from chipcompiler.tools.ecc import gds_merge  # noqa: E402
from chipcompiler.tools.ecc.eccdb_module import EccDbModule  # noqa: E402
from chipcompiler.tools.ecc.gds_merge import (  # noqa: E402
    derive_gds_from_lefs,
    export_step_gds,
    merge_pdk_cell_layouts,
    merge_pdk_gds,
    pdk_gds_files,
)

ACTIVE = (2, 1)
METAL1 = (81, 1)
BOUNDARY = (351, 12)


def _write_library(path, cell_names):
    layout = db.Layout()
    layout.dbu = 0.001
    active = layout.layer(*ACTIVE)
    for name in cell_names:
        layout.create_cell(name).shapes(active).insert(db.Box(0, 0, 100, 100))
    layout.write(str(path))


def _write_abstract_design(path, masters):
    layout = db.Layout()
    layout.dbu = 0.001
    boundary = layout.layer(*BOUNDARY)
    metal1 = layout.layer(*METAL1)
    top = layout.create_cell("top")
    top.shapes(metal1).insert(db.Box(0, 0, 1000, 1000))
    for name in masters:
        master = layout.create_cell(f"Master_{name}")
        master.shapes(boundary).insert(db.Box(0, 0, 100, 100))
        top.insert(db.CellInstArray(master.cell_index(), db.Trans(0, 0)))
    layout.write(str(path))


def _layers(path):
    layout = db.Layout()
    layout.read(str(path))
    return {(layout.get_info(i).layer, layout.get_info(i).datatype) for i in layout.layer_indexes()}


def test_merge_fills_masters_from_pdk_gds(tmp_path):
    lib = tmp_path / "lib.gds"
    design = tmp_path / "design.gds"
    _write_library(lib, ["INVX1", "NAND2X1"])
    _write_abstract_design(design, ["INVX1", "NAND2X1", "MACRO"])
    assert ACTIVE not in _layers(design)

    result = merge_pdk_gds(design, [lib])

    assert sorted(result.merged) == ["INVX1", "NAND2X1"]
    assert result.missing == ["MACRO"]
    layers = _layers(design)
    assert ACTIVE in layers and BOUNDARY in layers and METAL1 in layers
    layout = db.Layout()
    layout.read(str(design))
    assert layout.top_cell().name == "top"
    assert layout.top_cell().dbbox() == db.DBox(0, 0, 1, 1)
    assert not (tmp_path / "design.gds.merge.tmp").exists()


def test_merge_without_masters_or_matches_is_a_no_op(tmp_path):
    design = tmp_path / "design.gds"
    _write_abstract_design(design, [])
    before = design.read_bytes()
    assert merge_pdk_gds(design, []).merged == []
    assert design.read_bytes() == before

    lib = tmp_path / "lib.gds"
    _write_library(lib, ["OTHER"])
    _write_abstract_design(design, ["UNMATCHED"])
    stat_before = design.stat()
    result = merge_pdk_gds(design, [lib])
    assert result.merged == []
    assert result.missing == ["UNMATCHED"]
    assert design.stat().st_mtime_ns == stat_before.st_mtime_ns


def test_pdk_gds_files_prefers_configured_and_derives_from_lefs(tmp_path):
    lib_dir = tmp_path / "cells"
    (lib_dir / "lef").mkdir(parents=True)
    (lib_dir / "gds").mkdir()
    lef = lib_dir / "lef" / "cells_ecos_ant.lef"
    lef.touch()
    gds = lib_dir / "gds" / "cells.gds"
    gds.touch()
    assert derive_gds_from_lefs([lef]) == [gds]
    assert pdk_gds_files(PDK(gds=[], lefs=[lef])) == [gds]
    other = tmp_path / "other.gds"
    other.touch()
    assert pdk_gds_files(PDK(gds=[other], lefs=[lef])) == [other]
    assert pdk_gds_files(PDK(gds=[tmp_path / "missing.gds"], lefs=[lef])) == []


@pytest.mark.parametrize("capability", [True, False, None])
def test_export_step_gds_uses_fallback_for_legacy_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, capability: bool | None
) -> None:
    gds = tmp_path / "out.gds"
    lib = tmp_path / "lib.gds"
    mapping = tmp_path / "layers.map"
    _write_library(lib, ["INVX1"])
    workspace = Workspace(directory=tmp_path, pdk=PDK(gds=[lib], mapping_file=mapping))
    step = EccStep(name=StepEnum.FILLER.value, output=EccOutput(gds=gds))
    if capability is None:
        monkeypatch.delattr(eccdb, "GDS_TRANSITIVE_LIBRARY_MERGE", raising=False)
    else:
        monkeypatch.setattr(eccdb, "GDS_TRANSITIVE_LIBRARY_MERGE", capability, raising=False)
    monkeypatch.setattr(eccdb, "GDS_EXPORT_REPORT", False, raising=False)
    merge = Mock(wraps=merge_pdk_cell_layouts)
    monkeypatch.setattr(gds_merge, "merge_pdk_cell_layouts", merge)
    native = Mock()
    native.write_gds.side_effect = lambda path, *_: _write_abstract_design(path, ["INVX1"])

    export_step_gds(workspace, step, EccDbModule(native))

    native.write_gds.assert_called_once_with(gds, mapping, [lib])
    if capability:
        merge.assert_not_called()
    else:
        merge.assert_called_once_with(workspace, step)
        assert ACTIVE in _layers(gds)


@pytest.mark.parametrize("missing", [[], ["MACRO", "PAD"], [f"CELL{i}" for i in range(11)]])
def test_export_step_gds_warns_about_native_abstract_masters(tmp_path, monkeypatch, missing):
    gds = tmp_path / "out.gds"
    lib = tmp_path / "lib.gds"
    lib.touch()
    mapping = tmp_path / "layers.map"
    workspace = Workspace(directory=tmp_path, pdk=PDK(gds=[lib], mapping_file=mapping))
    step = EccStep(name=StepEnum.FILLER.value, output=EccOutput(gds=gds))
    monkeypatch.setattr(eccdb, "GDS_TRANSITIVE_LIBRARY_MERGE", True, raising=False)
    warning = Mock()
    monkeypatch.setattr(workspace.logger, "warning", warning)
    module = Mock(spec=EccDbModule)
    module.gds_save.return_value = missing

    export_step_gds(workspace, step, module)

    module.gds_save.assert_called_once_with(
        output_path=gds, layer_map_path=mapping, lib_gds_paths=[lib]
    )
    if missing:
        sample = ", ".join(missing[:10])
        if len(missing) > 10:
            sample += " ..."
        warning.assert_called_once_with(
            "GDS merge: no PDK layout for %d cell(s), left abstract: %s", len(missing), sample
        )
    else:
        warning.assert_not_called()


def test_export_step_gds_fails_closed_when_pdk_merge_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gds = tmp_path / "out.gds"
    lib = tmp_path / "lib.gds"
    lib.touch()
    workspace = Workspace(
        directory=tmp_path, pdk=PDK(gds=[lib], mapping_file=tmp_path / "layers.map")
    )
    step = EccStep(name=StepEnum.FILLER.value, output=EccOutput(gds=gds))
    monkeypatch.setattr(eccdb, "GDS_TRANSITIVE_LIBRARY_MERGE", False, raising=False)
    monkeypatch.setattr(gds_merge, "merge_pdk_gds", Mock(side_effect=RuntimeError("corrupt gds")))
    native = Mock()
    native.write_gds.side_effect = lambda path, *_: path.touch()

    with pytest.raises(RuntimeError) as exc_info:
        export_step_gds(workspace, step, EccDbModule(native))

    assert str(exc_info.value) == f"Failed to merge PDK GDS into {gds}"


def test_legacy_gds_keeps_referenced_library_cells_under_the_design_top(tmp_path):
    path = tmp_path / "legacy.gds"
    layout = db.Layout()
    top = layout.create_cell("top")
    used = layout.create_cell("used")
    layout.create_cell("unused")
    top.insert(db.CellInstArray(used.cell_index(), db.Trans()))
    layout.write(str(path))

    merge_pdk_gds(path, [], top_name="top")

    result = db.Layout()
    result.read(str(path))
    assert [cell.name for cell in result.top_cells()] == ["top"]
    assert {cell.name for cell in result.each_cell()} == {"top", "used"}


def test_merge_strips_abstract_lef_obs_and_pin_shapes_preserving_chipblk(tmp_path):
    lib = tmp_path / "lib.gds"
    design = tmp_path / "design.gds"
    _write_library(lib, ["PADX1"])

    layout = db.Layout()
    layout.dbu = 0.001
    boundary = layout.layer(*BOUNDARY)
    metal1 = layout.layer(*METAL1)
    metal4 = layout.layer(84, 1)
    top = layout.create_cell("top")

    matched = layout.create_cell("Master_PADX1")
    matched.shapes(boundary).insert(db.Box(0, 0, 30000, 119500))
    matched.shapes(metal1).insert(db.Box(0, 0, 30000, 119500))
    matched.shapes(metal4).insert(db.Box(0, 0, 30000, 119500))
    top.insert(db.CellInstArray(matched.cell_index(), db.Trans(0, 0)))

    unmatched = layout.create_cell("Master_UNMATCHED")
    unmatched.shapes(boundary).insert(db.Box(0, 0, 1000, 1000))
    unmatched.shapes(metal1).insert(db.Box(100, 100, 900, 900))
    top.insert(db.CellInstArray(unmatched.cell_index(), db.Trans(40000, 0)))
    layout.write(str(design))

    result = merge_pdk_gds(design, [lib])

    assert result.merged == ["PADX1"]
    assert result.missing == ["UNMATCHED"]

    merged = db.Layout()
    merged.read(str(design))
    pad_cell = merged.cell("Master_PADX1")
    assert pad_cell.shapes(merged.find_layer(*BOUNDARY)).size() == 1
    assert pad_cell.shapes(merged.find_layer(*ACTIVE)).size() == 1
    m1_layer = merged.find_layer(*METAL1)
    assert m1_layer is None or pad_cell.shapes(m1_layer).size() == 0
    m4_layer = merged.find_layer(84, 1)
    assert m4_layer is None or pad_cell.shapes(m4_layer).size() == 0

    unmatched_cell = merged.cell("Master_UNMATCHED")
    assert unmatched_cell.shapes(merged.find_layer(*BOUNDARY)).size() == 1
    assert unmatched_cell.shapes(merged.find_layer(*METAL1)).size() == 1
