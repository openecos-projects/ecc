import shutil
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccStep, OriginDesign, Workspace
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.engine.step.input_bindings import bind_design_inputs
from chipcompiler.engine.step.worker.runner import _build_requested_step
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.gds_merge import GdsMergeOutcome, _file_sha256, gds_merge_metadata_path
from chipcompiler.tools.ecc.gds_provenance import (
    provenance_path,
    record_filler_provenance,
    reuse_filler_gds,
)
from chipcompiler.tools.ecc.geometry_reuse import (
    publish_reused_design_files,
    publish_reused_geometry,
)
from chipcompiler.tools.ecc.harden_layout import save_harden_layout
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.geometry import validate_manifest
from chipcompiler.utility import json_write
from test.geometry_fixture import V2_COUNTS, V2_FILES


def _case(root, name):
    workspace = Workspace(directory=root, design=OriginDesign(name="chip", top_module="chip"))
    filler = build_step(workspace, "filler", input_def=None, input_verilog=None)
    build_step_space(filler)
    for path in (filler.output.def_, filler.output.verilog, filler.output.image):
        assert path
        path.write_text(path.name)
    design = DesignFiles(def_=filler.output.def_, verilog=filler.output.verilog)
    step = build_step(workspace, name, input_def=design.def_, input_verilog=design.verilog)
    build_step_space(step)
    assert step.directory and filler.directory
    write_response(
        filler.directory,
        StepResponse(
            step="filler",
            tool="ecc",
            attempt_id="a",
            status=ResponseStatus.SUCCESS,
            design=design,
            design_states=frozenset(),
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    write_request(
        StepRequest(
            workspace_directory=root,
            step=name,
            tool="ecc",
            step_directory=step.directory.name,
            attempt_id="b",
            inputs=StepInputs(design=design),
            design_source=UpstreamResponse(filler.directory.name, "a"),
            upstream={},
            final_step=False,
            layout_image=True,
        )
    )
    return workspace, filler, step


def _geometry(path: Path, version=1):
    fields = {
        "active_epoch": "2",
        "shape_count": "1",
        "owner_count": "1",
        "payload_size": "0",
        "dbu_per_micron": "1000",
        "clock_tree_meta": "removed",
        "display.0000": "removed",
        "drc": "removed",
    }
    keys = (
        "meta shapes owners payload names name_index sidmap delta layers sites masters "
        "grids connectivity nets buses groups"
    )
    files = {key: f"geometry.{key}.bin" for key in keys.split()}
    files["vias"] = "geometry.vias.txt"
    if version == 2:
        files.update(V2_FILES)
        fields.update(V2_COUNTS)
    else:
        files["view"] = "geometry.view.bin"
    for idx, (key, name) in enumerate(files.items()):
        value = f"epochs/{1 + idx % 2}/{name}"
        fields[key] = value
        (path / value).parent.mkdir(parents=True, exist_ok=True)
        (path / value).write_text(key)
    fields["schema_version"] = str(version)
    (path / "geometry.manifest").write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
    return fields


@pytest.mark.parametrize("reuse", [False, True])
def test_lazy_harden_only_reuses_an_existing_view_without_a_design_def(tmp_path, reuse):
    from chipcompiler.storage.artifacts.response import build_step_response

    workspace, filler, step = _case(tmp_path, "harden")
    workspace.logger = Mock()
    workspace.parameters.data.update({"geometry": {"mode": "lazy"}, "skip_display_plots": True})
    assert step.directory is not None and step.output.image is not None
    if reuse:
        assert filler.output.geometry is not None
        _geometry(filler.output.geometry, 2)
    manifest = step.output.geometry_manifest
    assert manifest is not None
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("stale")
    marker = manifest.with_name("headless.json")
    marker.write_text("stale")
    step.output.image.write_bytes(b"stale")
    module = Mock()
    save_harden_layout(workspace, step, module)
    module.geometry_snapshot_save.assert_not_called()
    workspace.logger.warning.assert_not_called()
    assert manifest.is_file() is reuse
    assert not marker.exists() and not step.output.image.exists()
    response = build_step_response(
        load_request(step.directory), step, succeeded=True, declared_spef=None
    )
    assert response.design == DesignFiles()


@pytest.mark.parametrize("name", ["harden", "sta"])
def test_worker_reuses_only_sealed_filler_outputs(tmp_path, name):
    workspace, filler, planned = _case(tmp_path, name)
    assert filler.directory is not None and planned.directory is not None
    assert filler.output.dir is not None
    store = GenerationStore(filler.directory, "filler")
    staging = store.prepare_staging("a")
    shutil.copy2(filler.directory / "rsp.json", staging / "rsp.json")
    shutil.copytree(filler.output.dir, staging / "output")
    _geometry(staging / "output/geometry", 2)
    head = store.commit_generation("a").head
    request = replace(
        load_request(planned.directory),
        design_source=UpstreamResponse(
            filler.directory.name, "a", head.manifest_sha256, require_committed=True
        ),
    )
    write_request(request)
    # The public outputs now belong to a different run.
    assert filler.output.geometry is not None
    _geometry(filler.output.geometry, 1)
    assert filler.output.def_ and filler.output.verilog and filler.output.image
    for path in (filler.output.def_, filler.output.verilog, filler.output.image):
        path.write_text("mirror")
    assert not publish_reused_geometry(workspace, planned)
    workspace.logger = Mock()
    if name == "harden":
        workspace.parameters.data.update(
            {"geometry": {"mode": "lazy"}, "replay": {"enabled": False}}
        )
        assert planned.output.geometry and planned.output.geometry_manifest
        planned.output.geometry.mkdir(parents=True, exist_ok=True)
        planned.output.geometry_manifest.write_text("stale")
    with ExitStack() as pins:
        step = _build_requested_step(workspace, bind_design_inputs(request, pins))
        assert isinstance(step, EccStep)
        source = filler.directory / ".generations/a/output"
        assert step.input.def_ == source / "chip_filler.def.gz"
        if name == "harden":
            module = Mock()
            save_harden_layout(workspace, step, module)
            module.geometry_snapshot_save.assert_not_called()
        else:
            assert publish_reused_design_files(workspace, step)
            assert step.output.def_ and step.output.verilog
            assert step.output.def_.read_text() == filler.output.def_.name
            assert step.output.verilog.read_text() == filler.output.verilog.name
            assert publish_reused_geometry(workspace, step)
        assert step.output.geometry_manifest and step.output.image
        assert validate_manifest(step.output.geometry_manifest)["schema_version"] == "2"
        assert step.output.image.read_text() == filler.output.image.name
        assert all(path.stat().st_nlink == 1 for path in source.rglob("*") if path.is_file())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("name", ["sta", "drc"])
def test_independent_manifest_multi_epoch_and_native_overwrite(tmp_path, name, version):
    workspace, filler, step = _case(tmp_path, name)
    src, dst = filler.output.geometry, step.output.geometry
    assert src and dst
    fields = _geometry(src, version)
    assert publish_reused_design_files(workspace, step)
    assert step.output.def_ and filler.output.def_ and step.output.verilog and filler.output.verilog
    assert step.output.def_.samefile(filler.output.def_)
    assert step.output.verilog.samefile(filler.output.verilog)

    def export(path):
        Path(path).write_text("drc")
        return True

    if name == "drc":
        assert not publish_reused_geometry(workspace, step)
    assert publish_reused_geometry(
        workspace, step, drc_display_exporter=export if name == "drc" else None
    )
    manifest = dst / "geometry.manifest"
    links = dict(row.split("=") for row in manifest.read_text().splitlines())
    assert not manifest.samefile(src / "geometry.manifest")
    assert {"clock_tree_meta", "display.0000"}.isdisjoint(links)
    assert ("drc" in links) == (name == "drc")
    assert links["schema_version"] == str(version)
    assert ("view" in links) == (version == 1)
    if version == 2:
        assert V2_COUNTS.items() <= links.items()
    for key, value in fields.items():
        if value.startswith("epochs/"):
            assert (dst / links[key]).samefile(src / value)
    assert (
        step.output.image
        and filler.output.image
        and step.output.image.samefile(filler.output.image)
    )
    native = object.__new__(ECCToolsModule)
    native.ecc = Mock()
    native.ecc.def_save.side_effect = lambda def_name: def_name.write_text("new")
    native.def_save(step.output.def_)
    assert filler.output.def_.read_text() == filler.output.def_.name


@pytest.mark.parametrize(
    "key", ["view", "instances", "wires", "wire_count", "grids", "schema_version"]
)
def test_reuse_rejects_invalid_v2_base(tmp_path, key):
    workspace, filler, step = _case(tmp_path, "sta")
    src = filler.output.geometry
    assert src
    fields = _geometry(src, 2)
    if key == "view":
        fields[key] = ""
    elif key == "schema_version":
        fields[key] = "99"
    else:
        del fields[key]
    (src / "geometry.manifest").write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
    assert not publish_reused_geometry(workspace, step)


def test_rejects_manifest_escape_and_divergent_inputs(tmp_path):
    workspace, filler, step = _case(tmp_path, "lvs")
    assert filler.output.geometry
    fields = _geometry(filler.output.geometry)
    blob = filler.output.geometry / fields["owners"]
    blob.unlink()
    blob.symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_text("external")
    assert not publish_reused_geometry(workspace, step)
    step.input.verilog = tmp_path / "other.v.gz"
    assert not publish_reused_design_files(workspace, step)


def test_gds_reuse_preserves_inode_mtime_and_checks_all_inputs(tmp_path):
    from chipcompiler.replay.storage import current_artifact

    workspace, filler, step = _case(tmp_path, "harden")
    pdk = workspace.pdk
    pdk.mapping_file = tmp_path / "layers.map"
    pdk.lefs = [tmp_path / "a.lef", tmp_path / "b.lef"]
    pdk.gds = [tmp_path / "a.gds", tmp_path / "b.gds"]
    gds = filler.output.gds
    target = step.output.gds
    assert gds and target and filler.output.def_
    files = [pdk.mapping_file, *pdk.lefs, *pdk.gds, gds]
    for path in files:
        path.write_text(path.name)
    merge = GdsMergeOutcome("complete", 2, 0, _file_sha256(gds)).to_dict()
    assert json_write(gds_merge_metadata_path(gds), merge)
    record_filler_provenance(workspace, filler)
    started = provenance_path(gds).stat().st_mtime_ns
    old = gds.stat().st_mtime_ns
    assert reuse_filler_gds(workspace, step)
    assert target.samefile(gds) and gds.stat().st_mtime_ns == old
    assert current_artifact(target, started, workspace_dir=tmp_path) == target
    assert not gds_merge_metadata_path(target).samefile(gds_merge_metadata_path(gds))
    target.unlink()
    for path in [*files, filler.output.def_]:
        before = path.read_bytes()
        path.write_text("edited")
        assert not reuse_filler_gds(workspace, step)
        path.write_bytes(before)
    for paths in [pdk.gds, pdk.lefs]:
        paths.reverse()
        assert not reuse_filler_gds(workspace, step)
        paths.reverse()
    workspace.design.top_module = "another"
    assert not reuse_filler_gds(workspace, step)
    workspace.design.top_module = "chip"
    assert json_write(gds_merge_metadata_path(gds), merge | {"missing_count": 1})
    assert not reuse_filler_gds(workspace, step)


def test_gds_reuse_tracks_discovered_macro_sibling_and_missing_declared_gds(tmp_path):
    db = pytest.importorskip("klayout.db")

    workspace, filler, step = _case(tmp_path, "harden")
    pdk = workspace.pdk
    mapping_file = tmp_path / "layers.map"
    mapping_file.write_text("map")
    pdk.mapping_file = mapping_file

    base_gds = tmp_path / "std.gds"
    base_layout = db.Layout()
    base_layout.create_cell("INV").shapes(base_layout.layer(2, 1)).insert(db.Box(0, 0, 100, 100))
    base_layout.write(str(base_gds))

    macro_lef = tmp_path / "core_harden.lef"
    macro_lef.write_text("MACRO CORE\n CLASS BLOCK ;\nEND CORE\n")
    macro_gds = macro_lef.with_suffix(".gds")
    macro_layout = db.Layout()
    macro_layout.create_cell("CORE").shapes(macro_layout.layer(2, 1)).insert(db.Box(0, 0, 100, 100))
    macro_layout.write(str(macro_gds))

    pdk.lefs = [macro_lef]
    pdk.gds = [base_gds]
    gds = filler.output.gds
    target = step.output.gds
    assert gds and target
    gds.write_bytes(b"filler-gds")
    merge = GdsMergeOutcome("complete", 2, 0, _file_sha256(gds)).to_dict()
    assert json_write(gds_merge_metadata_path(gds), merge)
    record_filler_provenance(workspace, filler)
    assert reuse_filler_gds(workspace, step)
    target.unlink()

    # Modifying the discovered sibling macro GDS invalidates reuse.
    original_macro = macro_gds.read_bytes()
    changed = db.Layout()
    changed.create_cell("CORE").shapes(changed.layer(2, 1)).insert(db.Box(0, 0, 200, 200))
    changed.write(str(macro_gds))
    assert not reuse_filler_gds(workspace, step)

    # Restoring the sibling permits reuse again; deleting it invalidates reuse.
    macro_gds.write_bytes(original_macro)
    assert reuse_filler_gds(workspace, step)
    target.unlink()
    macro_gds.unlink()
    assert not reuse_filler_gds(workspace, step)
    macro_gds.write_bytes(original_macro)

    # Adding a missing declared pdk.gds path invalidates reuse.
    pdk.gds.append(tmp_path / "missing.gds")
    assert not reuse_filler_gds(workspace, step)
