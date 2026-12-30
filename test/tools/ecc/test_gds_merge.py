from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest

eccdb = import_module("ecc_tools_bin.ecc_py").eccdb
db = pytest.importorskip("klayout.db")

from chipcompiler.data import (  # noqa: E402
    EccOutput,
    EccStep,
    OriginDesign,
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


def test_native_report_names_unmerged_masters_in_signoff(tmp_path):
    from chipcompiler.data.artifacts.gds import missing_master_summary

    gds = tmp_path / "out.gds"
    gds.touch()
    lib = tmp_path / "lib.gds"
    lib.touch()
    workspace = Workspace(directory=tmp_path, pdk=PDK(gds=[lib]))
    step = EccStep(name=StepEnum.FILLER.value, output=EccOutput(gds=gds))
    module = Mock(spec=EccDbModule)
    module.gds_save.return_value = {"merged_masters": ["BUF"], "abstract_masters": ["PAD"]}
    export_step_gds(workspace, step, module)
    assert missing_master_summary(gds_merge.gds_merge_metadata_path(gds)) == (
        "Non-manufacturing GDS with unmerged abstract masters: PAD"
    )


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


@pytest.mark.parametrize("name", ["filler", "harden"])
def test_streamout_discovers_hardened_macro_siblings(tmp_path, name):
    import json

    from chipcompiler.tools.ecc.gds_merge import (
        gds_completeness_item,
        workspace_gds_libraries,
    )

    base = tmp_path / "std.gds"
    _write_library(base, ["INV"])

    cores = ["case1_counter", "case2_alu", "case3_shift"]
    lefs = []
    layouts = []
    for core in cores:
        lef = tmp_path / f"{core}_harden.lef"
        lef.write_text(f"MACRO {core}\n CLASS BLOCK ;\nEND {core}\n")
        sibling = lef.with_suffix(".gds")
        _write_library(sibling, [core])
        lefs.append(lef)
        layouts.append(sibling)

    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(gds=[base], lefs=lefs),
        design=OriginDesign(name="mpc"),
    )
    design = tmp_path / f"mpc_{name}.gds"
    step = EccStep(name=name, output=EccOutput(gds=design))
    _write_abstract_design(design, ["INV", *cores])

    assert pdk_gds_files(workspace.pdk) == [base]
    assert workspace_gds_libraries(workspace) == [base, *[p.resolve() for p in layouts]]
    assert merge_pdk_cell_layouts(workspace, step)

    metadata = json.loads(design.with_suffix(".merge.json").read_text())
    assert metadata["status"] == "complete"
    assert metadata["merged_count"] == 4
    assert metadata["missing_count"] == 0
    assert gds_completeness_item(name, design, design.name) is None

    layout = db.Layout()
    layout.read(str(design))
    active = layout.find_layer(*ACTIVE)
    assert all(layout.cell(f"Master_{core}").shapes(active).size() == 1 for core in cores)


def test_explicit_macro_layout_wins_over_sibling(tmp_path):
    from chipcompiler.tools.ecc.gds_merge import workspace_gds_libraries

    lef = tmp_path / "ram_harden.lef"
    lef.write_text("MACRO RAM\n CLASS BLOCK ;\nEND RAM\n")
    sibling = lef.with_suffix(".gds")
    _write_library(sibling, ["RAM"])

    explicit = tmp_path / "explicit.gds"
    layout = db.Layout()
    layout.dbu = 0.001
    layer = layout.layer(84, 1)
    layout.create_cell("RAM").shapes(layer).insert(db.Box(0, 0, 200, 200))
    layout.write(str(explicit))

    workspace = Workspace(
        directory=tmp_path,
        pdk=PDK(gds=[explicit], lefs=[lef]),
        design=OriginDesign(name="chip"),
    )
    assert workspace_gds_libraries(workspace) == [explicit]

    design = tmp_path / "chip_harden.gds"
    step = EccStep(name=StepEnum.HARDEN.value, output=EccOutput(gds=design))
    _write_abstract_design(design, ["RAM"])
    assert merge_pdk_cell_layouts(workspace, step)
    merged = db.Layout()
    merged.read(str(design))
    ram_cell = merged.cell("Master_RAM")
    assert merged.find_layer(84, 1) is not None
    assert ram_cell.shapes(merged.find_layer(84, 1)).size() == 1
    assert merged.find_layer(*ACTIVE) is None


def test_macro_sibling_validation_and_isolation_guards(tmp_path):
    import gzip
    import json

    from chipcompiler.diagnostics.core.model import StepDiagnosticError
    from chipcompiler.tools.ecc.gds_merge import (
        gds_merge_metadata_path,
        missing_macro_layouts,
        workspace_gds_libraries,
    )

    # 1. CORE/PAD-only LEFs never trigger sibling discovery.
    std_lef = tmp_path / "std.lef"
    std_lef.write_text("MACRO INV\n CLASS CORE ;\nEND INV\nMACRO PAD\n CLASS PAD ;\nEND PAD\n")
    _write_library(std_lef.with_suffix(".gds"), ["INV", "PAD"])
    std_ws = Workspace(directory=tmp_path, pdk=PDK(gds=[], lefs=[std_lef]))
    assert workspace_gds_libraries(std_ws) == []

    # 2. Wrong-name or nested-only match in sibling remains missing.
    bad_lef = tmp_path / "nested.lef"
    bad_lef.write_text("MACRO TARGET\n CLASS BLOCK ;\nEND TARGET\n")
    nested = db.Layout()
    nested.dbu = 0.001
    top = nested.create_cell("WRAPPER")
    child = nested.create_cell("TARGET")
    child.shapes(nested.layer(*ACTIVE)).insert(db.Box(0, 0, 100, 100))
    top.insert(db.CellInstArray(child.cell_index(), db.Trans(0, 0)))
    nested.write(str(bad_lef.with_suffix(".gds")))
    assert missing_macro_layouts([bad_lef], []) == ["TARGET"]

    # 3. Sibling declaring A with an internal B cannot satisfy missing B.
    lef_a = tmp_path / "macro_a.lef"
    lef_a.write_text("MACRO A\n CLASS BLOCK ;\nEND A\n")
    gds_a = lef_a.with_suffix(".gds")
    la = db.Layout()
    la.dbu = 0.001
    cell_a = la.create_cell("A")
    cell_b = la.create_cell("B")
    cell_b.shapes(la.layer(*ACTIVE)).insert(db.Box(0, 0, 50, 50))
    cell_a.insert(db.CellInstArray(cell_b.cell_index(), db.Trans(0, 0)))
    la.write(str(gds_a))

    lef_b = tmp_path / "macro_b.lef"
    lef_b.write_text("MACRO B\n CLASS BLOCK ;\nEND B\n")
    ws_ab = Workspace(directory=tmp_path, pdk=PDK(gds=[], lefs=[lef_a, lef_b]))
    design_ab = tmp_path / "ab_harden.gds"
    _write_abstract_design(design_ab, ["A", "B"])
    step_ab = EccStep(name=StepEnum.HARDEN.value, output=EccOutput(gds=design_ab))
    assert merge_pdk_cell_layouts(ws_ab, step_ab)
    meta_ab = json.loads(gds_merge_metadata_path(design_ab).read_text())
    assert meta_ab["status"] == "partial"
    assert [entry["master"] for entry in meta_ab["unmerged_abstract_masters"]] == ["B"]

    # 4. Gzipped LEF resolves sibling .gds.
    gz_lef = tmp_path / "gzblock.lef.gz"
    with gzip.open(gz_lef, "wt") as stream:
        stream.write("MACRO GZBLOCK\n CLASS BLOCK ;\nEND GZBLOCK\n")
    _write_library(tmp_path / "gzblock.gds", ["GZBLOCK"])
    assert missing_macro_layouts([gz_lef], []) == []

    # 5. Incomplete child merge sidecar prevents automatic sibling acceptance.
    inc_lef = tmp_path / "inc_harden.lef"
    inc_lef.write_text("MACRO INC\n CLASS BLOCK ;\nEND INC\n")
    inc_gds = inc_lef.with_suffix(".gds")
    _write_library(inc_gds, ["INC"])
    gds_merge_metadata_path(inc_gds).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "partial",
                "merged_count": 1,
                "missing_count": 1,
                "gds_sha256": "0" * 64,
                "advisory": "incomplete child",
            }
        )
    )
    assert missing_macro_layouts([inc_lef], []) == ["INC"]

    # 6. Missing declared pdk.gds still raises harden missing_pdk_gds even with a valid sibling.
    ws_missing = Workspace(
        directory=tmp_path,
        pdk=PDK(gds=[tmp_path / "declared_missing.gds"], lefs=[lef_a]),
    )
    design_missing = tmp_path / "missing_harden.gds"
    _write_abstract_design(design_missing, ["A"])
    with pytest.raises(StepDiagnosticError) as exc:
        merge_pdk_cell_layouts(
            ws_missing, EccStep(name=StepEnum.HARDEN.value, output=EccOutput(gds=design_missing))
        )
    assert exc.value.error.facts is not None
    assert exc.value.error.facts["reason"] == "missing_pdk_gds"


def test_macro_copy_tree_preserves_colliding_subcells(tmp_path):
    base = tmp_path / "std.gds"
    _write_library(base, ["INV"])

    def _write_core_with_inv(path, core_name, width):
        layout = db.Layout()
        layout.dbu = 0.001
        active = layout.layer(*ACTIVE)
        top = layout.create_cell(core_name)
        inv = layout.create_cell("Master_INV")
        inv.shapes(active).insert(db.Box(0, 0, width, width))
        top.insert(db.CellInstArray(inv.cell_index(), db.Trans(0, 0)))
        layout.write(str(path))

    lefs = []
    for name, width in (("CORE1", 200), ("CORE2", 300)):
        lef = tmp_path / f"{name}_harden.lef"
        lef.write_text(f"MACRO {name}\n CLASS BLOCK ;\nEND {name}\n")
        _write_core_with_inv(lef.with_suffix(".gds"), name, width)
        lefs.append(lef)

    design = tmp_path / "top_harden.gds"
    _write_abstract_design(design, ["INV", "CORE1", "CORE2"])
    ws = Workspace(directory=tmp_path, pdk=PDK(gds=[base], lefs=lefs))
    assert merge_pdk_cell_layouts(
        ws, EccStep(name=StepEnum.HARDEN.value, output=EccOutput(gds=design))
    )

    reloaded = db.Layout()
    reloaded.read(str(design))
    assert [cell.name for cell in reloaded.top_cells()] == ["top"]
    assert reloaded.cell("Master_INV").bbox() == db.Box(0, 0, 100, 100)
    assert reloaded.cell("Master_CORE1").bbox() == db.Box(0, 0, 200, 200)
    assert reloaded.cell("Master_CORE2").bbox() == db.Box(0, 0, 300, 300)
