import os
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.data.handshake.files import REQ_FILE
from chipcompiler.tools.ecc.binary_v3_toc import inspect_binary_v3
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from test.flow_fixture import bind_design_producer


def test_thumbnail_is_staged_in_its_new_destination_parent(tmp_path):
    output = SimpleNamespace(
        db=tmp_path / "output" / "design.edb",
        image=tmp_path / "other" / "nested" / "thumbnail.png",
    )
    step = SimpleNamespace(name="routing", output=output)

    def save_data(path, *, codec):
        path.write_bytes(b"bundle")

    def render_thumbnail(path):
        assert path.parent.parent == output.image.parent
        path.write_bytes(b"thumbnail")

    module = SimpleNamespace(save_data=save_data, render_thumbnail_png=render_thumbnail)

    assert save_eccdb_snapshot(Workspace(directory=tmp_path), step, module)
    assert output.db.read_bytes() == b"bundle"
    assert output.image.read_bytes() == b"thumbnail"


def test_numbered_filler_without_geometry_removes_stale_thumbnail(tmp_path):
    output_dir = tmp_path / "13_filler_ecc" / "output"
    output_dir.mkdir(parents=True)
    old_image = output_dir / "thumbnail.png"
    old_image.touch()
    step = SimpleNamespace(
        name="filler",
        tool="ecc",
        output=SimpleNamespace(db=output_dir / "design.edb", image=None),
    )

    def save_data(path, *, codec):
        path.write_bytes(b"bundle")
        return True

    module = SimpleNamespace(save_data=save_data)
    assert save_eccdb_snapshot(Workspace(directory=tmp_path), step, module)
    assert step.output.db.read_bytes() == b"bundle"
    assert not old_image.exists()
    assert not (tmp_path / "filler_ecc").exists()


@pytest.mark.parametrize("step_name", ["lvs", "drc"])
@pytest.mark.parametrize("image_state", ["published", "old", "replaced", "unverified", "prior_run"])
def test_snapshot_uses_step_owned_packs_and_refreshes_stale_thumbnail(
    tmp_path, step_name, image_state
):
    from ecc_tools_bin.ecc_py import eccdb

    upstream = tmp_path / "routing_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle = upstream / "design.edb"
    image = upstream / "thumbnail.png"
    database = database_type().create_empty()
    database.packs.add_drc_violation(eccdb.Rect(1, 1, 2, 2), "Spacing", "M1")
    workspace = Workspace(directory=tmp_path)
    database.write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    image.write_bytes(b"thumbnail")
    if image_state == "old":
        os.utime(image, ns=(1, 1))
    if image_state == "prior_run":
        os.utime(bundle, ns=(1, 1))
        os.utime(image, ns=(2, 2))
        producer_request = upstream.parent / REQ_FILE
        producer_request.touch()
        os.utime(producer_request, ns=(3, 3))
    module = EccDbModule(database)
    module.render_thumbnail_png = Mock(side_effect=lambda path: path.write_bytes(b"fresh"))
    step = build_step(workspace, step_name, None, None, bundle)
    if image_state != "unverified":
        bind_design_producer(step, DesignFiles(db=bundle))
    if image_state == "replaced":
        publication = (upstream.parent / "rsp.json").stat().st_mtime_ns
        os.utime(image, ns=(publication + 1, publication + 1))

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    assert step.output.image is not None
    assert step.output.db is not None
    if image_state != "published":
        module.render_thumbnail_png.assert_called_once()
        assert step.output.image.read_bytes() == b"fresh"
    else:
        module.render_thumbnail_png.assert_not_called()
        assert step.output.image.read_bytes() == image.read_bytes()
    assert bool(database_type().open_binary(step.output.db).packs.drc_violations()) == (
        step_name == "drc"
    )
    assert database_type().open_binary(bundle).packs.drc_violations()


def test_snapshot_rewrites_bundle_when_codec_changes(tmp_path):
    source = tmp_path / "upstream.edb"
    output = tmp_path / "output" / "design.edb"
    step = SimpleNamespace(
        name="sta", input=SimpleNamespace(db=source), output=SimpleNamespace(db=output, image=None)
    )
    workspace = Workspace(directory=tmp_path)
    database = database_type().create_empty()
    database.write_binary(source, codec=geometry_snapshot_codec(workspace))
    workspace.parameters.data["geometry"] = {"snapshot_codec": "none"}

    assert save_eccdb_snapshot(workspace, step, EccDbModule(database), reuse_inputs=True)
    assert {entry.codec for entry in inspect_binary_v3(output).chunks.values()} == {0}
    assert output.read_bytes() != source.read_bytes()


def test_read_only_snapshot_rewrites_bundle_with_clock_tree(tmp_path):
    source = tmp_path / "upstream.edb"
    output = tmp_path / "output" / "design.edb"
    step = SimpleNamespace(
        name="sta", input=SimpleNamespace(db=source), output=SimpleNamespace(db=output, image=None)
    )
    workspace = Workspace(directory=tmp_path)
    database = database_type().create_empty()
    database.packs.capture_clock_tree_topology()
    database.write_binary(source, codec=geometry_snapshot_codec(workspace))
    module = EccDbModule(database)

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    assert database_type().open_binary(output).packs.clock_tree_summary() is None
    assert database_type().open_binary(source).packs.clock_tree_summary() is not None


@pytest.mark.parametrize("corruption", ["chunk", "stride", "raw_bytes"])
def test_copy_only_snapshot_rejects_corrupt_archive_before_publish(tmp_path, corruption):
    source = tmp_path / "upstream.edb"
    output = tmp_path / "design.edb"
    output.write_bytes(b"previous snapshot")
    step = SimpleNamespace(
        name="post_route_lec",
        input=SimpleNamespace(db=source),
        output=SimpleNamespace(db=output, image=None),
    )
    workspace = Workspace(directory=tmp_path)
    database_type().create_empty().write_binary(source, codec=geometry_snapshot_codec(workspace))
    toc = inspect_binary_v3(source)
    data = bytearray(source.read_bytes())
    if corruption == "chunk":
        offset = next(entry.offset for entry in toc.chunks.values() if entry.stored_bytes > 0)
        data[offset] ^= 1
    toc_offset, count = struct.unpack_from("<QI", data, 48)
    if corruption == "stride":
        struct.pack_into("<H", data, toc_offset + 10, 1)
    elif corruption == "raw_bytes":
        routing_entry = next(
            offset
            for offset in range(toc_offset, toc_offset + count * 40, 40)
            if struct.unpack_from("<I", data, offset)[0] == 0xA
        )
        struct.pack_into("<Q", data, routing_entry + 32, toc.chunks[0xA].raw_bytes + 1)
    source.write_bytes(data)

    if corruption == "chunk":
        assert inspect_binary_v3(source) == toc
    elif corruption == "raw_bytes":
        assert inspect_binary_v3(source) != toc
        database_type().open_binary(source, load_mask="global_only").info()
    assert not save_eccdb_snapshot(workspace, step, None, reuse_inputs=True)
    assert output.read_bytes() == b"previous snapshot"
