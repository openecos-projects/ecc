import pytest

db = pytest.importorskip("klayout.db")

from chipcompiler.data import (  # noqa: E402
    EccData,
    EccOutput,
    EccStep,
    OriginDesign,
    StepEnum,
    Workspace,
)
from chipcompiler.data.pdk import PDK  # noqa: E402
from chipcompiler.tools.ecc import runner as ecc_runner  # noqa: E402
from chipcompiler.tools.ecc.gds_merge import (  # noqa: E402
    derive_gds_from_lefs,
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


def test_merge_pdk_cell_layouts_and_run_filler_fail_closed(tmp_path, monkeypatch):
    gds = tmp_path / "out.gds"
    lib = tmp_path / "lib.gds"
    _write_abstract_design(gds, ["INVX1"])
    _write_library(lib, ["INVX1"])
    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(name="ics55", gds=[lib], mapping_file=tmp_path / "layer.map"),
        design=OriginDesign(name="gcd", top_module="gcd"),
        config={StepEnum.FILLER.value: tmp_path / "filler.json"},
    )
    step = EccStep(
        name=StepEnum.FILLER.value,
        data=EccData(steps={StepEnum.FILLER.value: tmp_path / "data"}),
        output=EccOutput(gds=gds),
    )

    def boom(*_args, **_kwargs):
        raise RuntimeError("corrupt gds")

    monkeypatch.setattr("chipcompiler.tools.ecc.gds_merge.merge_pdk_gds", boom)
    assert merge_pdk_cell_layouts(workspace, step) is False

    class FakeFiller:
        def init_mj(self, **_kwargs):
            return True

        def run_filler(self, **_kwargs):
            return True

        def destroy_mj(self):
            return True

        def gds_save(self, **_kwargs):
            return True

    class FakeSubFlow:
        def __init__(self, **_kwargs):
            pass

        def update_step(self, **_kwargs):
            pass

    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: FakeFiller())
    assert ecc_runner.run_filler(workspace, step) is False


def test_macro_preflight_matches_cells_not_filenames(tmp_path):
    import gzip

    from chipcompiler.tools.ecc.gds_merge import missing_macro_layouts

    lef = tmp_path / "blocks.lef.gz"
    with gzip.open(lef, "wt") as stream:
        stream.write(
            "# MACRO COMMENT\n# CLASS BLOCK ;\n"
            "MACRO inv\n CLASS CORE ;\nEND inv\n"
            "MACRO pad\n CLASS PAD INPUT ;\nEND pad\n"
            "MACRO mem\n CLASS BLOCK ;\nEND mem\n"
            "MACRO Mem\n CLASS BLOCK BLACKBOX ;\nEND Mem\n"
            "MACRO pll\n CLASS BLOCK ;\nEND pll\n"
        )
    lib = tmp_path / "Mem.gds"
    _write_library(lib, ["mem"])
    assert missing_macro_layouts([lef], [lib]) == ["Mem", "pll"]
    more = tmp_path / "more.gds"
    _write_library(more, ["pll", "Mem"])
    assert missing_macro_layouts([lef], [lib, more]) == []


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


@pytest.mark.parametrize("name", ["filler", "harden"])
def test_partial_merge_names_masters_and_counts_instances(tmp_path, name):
    import json

    from chipcompiler.analysis.qor import build_qor_analysis
    from chipcompiler.data.step import StepDirectories
    from chipcompiler.tools.ecc.builder import build_step, build_step_space
    from chipcompiler.tools.ecc.signoff.artifacts import _step_artifact_items

    lib = tmp_path / "lib.gds"
    _write_library(lib, ["INV"])
    workspace = Workspace(directory=tmp_path, pdk=PDK(gds=[lib]), design=OriginDesign(name="chip"))
    directory = StepDirectories.from_records(tmp_path, []).path(name)
    workspace.flow.data["steps"] = [
        {
            "name": name,
            "directory": directory.name,
            "state": "Success",
            "tool": "ecc",
            "category": "pnr",
        }
    ]
    step = build_step(workspace, name, None, None, step_directory=directory)
    build_step_space(step)
    assert step.output.gds
    _write_abstract_design(step.output.gds, ["INV", "SRAM"])
    layout = db.Layout()
    layout.read(str(step.output.gds))
    layout.top_cell().insert(
        db.CellInstArray(layout.cell("Master_SRAM").cell_index(), db.Trans(200, 0))
    )
    layout.write(str(step.output.gds))
    assert merge_pdk_cell_layouts(workspace, step)
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    check = items["quality.gds.macro_complete"]
    assert "SRAM (2 instances)" in check["summary"]
    assert check["blocked"] == (name == "harden")
    report = build_qor_analysis(workspace).to_dict()
    assert report["feasibility"]["verdict"] == "PHYSICAL_FAIL"
    diagnoses = {item["diagnosis_id"]: item for item in report["diagnoses"]}
    assert "SRAM" in diagnoses["diag.signoff.missing_macro_gds"]["interpretation"]
    assert json.loads(step.output.gds.with_suffix(".merge.json").read_text())[
        "unmerged_abstract_masters"
    ] == [{"master": "SRAM", "instance_count": 2}]
