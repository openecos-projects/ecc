import errno
import os
import shutil
import struct
import subprocess
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.flow.controls import geometry_snapshot_codec
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.data.handshake.files import REQ_FILE
from chipcompiler.tools.ecc import snapshot
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from chipcompiler.utility.binary_v3_toc import PACK_DRC_POD, inspect_binary_v3
from chipcompiler.utility.path import require_path
from test.flow_fixture import bind_design_producer


@pytest.fixture
def published_snapshot(tmp_path):
    source = tmp_path / "routing_ecc" / "output" / "design.edb"
    source.parent.mkdir(parents=True)
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, "sta", None, None, source)
    database_type().create_empty().write_binary(source, codec=geometry_snapshot_codec(workspace))
    source.with_name("thumbnail.png").write_bytes(b"upstream")
    bind_design_producer(step, DesignFiles(db=source))
    return workspace, step, source


@pytest.mark.parametrize("domain", ["tech", "library", "design"])
def test_load_requires_bundle_and_preserves_previous_session(published_snapshot, domain):
    _, _, source = published_snapshot
    module = EccDbModule()
    assert module.load_data(source)
    previous = module.eccdb_database
    standalone = source.with_name(f"standalone-{domain}.edb")
    previous.write_binary(standalone, domain=domain)

    with pytest.raises(ValueError, match="requires a self-contained Binary v3 bundle"):
        module.load_data(standalone)

    assert module.eccdb_database is previous
    assert module.loaded_from_bundle(source)
    assert not module.loaded_from_bundle(standalone)


def test_load_rejects_file_replaced_after_bundle_check(published_snapshot, monkeypatch):
    _, _, source = published_snapshot
    module = EccDbModule()
    assert module.load_data(source)
    previous = module.eccdb_database
    candidate = source.with_name("candidate.edb")
    shutil.copyfile(source, candidate)

    def replace_then_open(path):
        replacement = path.with_suffix(".tmp")
        previous.write_binary(replacement, domain="tech")
        replacement.replace(path)
        return database_type().open_binary(path)

    monkeypatch.setattr(
        "chipcompiler.tools.ecc.eccdb_module.database_type",
        lambda: SimpleNamespace(open_binary=replace_then_open),
    )
    with pytest.raises(ValueError, match="changed while loading"):
        module.load_data(candidate)
    assert module.eccdb_database is previous
    assert module.loaded_from_bundle(source)


def test_sta_reuses_verified_input_bundle_by_hardlink(published_snapshot):
    workspace, step, source = published_snapshot
    module = EccDbModule()
    assert module.load_data(source)
    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    assert source.samefile(require_path(step.output.db, "STA snapshot"))


def test_live_module_without_bundle_identity_saves_and_renders(
    published_snapshot, monkeypatch, thumbnail_renderer
):
    workspace, step, _ = published_snapshot
    module = SimpleNamespace(
        save_data=Mock(side_effect=lambda path, *, codec: path.write_bytes(b"live bundle")),
    )
    render_thumbnail = thumbnail_renderer(b"live thumbnail")
    copy = Mock(wraps=shutil.copyfile)
    monkeypatch.setattr(snapshot.shutil, "copyfile", copy)

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    copy.assert_not_called()
    module.save_data.assert_called_once()
    render_thumbnail.assert_called_once()
    assert require_path(step.output.db, "output bundle").read_bytes() == b"live bundle"
    assert require_path(step.output.image, "output thumbnail").read_bytes() == b"live thumbnail"


@pytest.mark.parametrize("live_module", [True, False], ids=["live-module", "copy-only"])
@pytest.mark.parametrize("change", [None, "source", "thumbnail", "republish", "copy_error"])
def test_snapshot_revalidates_staged_thumbnail(
    published_snapshot, monkeypatch, live_module, change, thumbnail_renderer
):
    workspace, step, source = published_snapshot
    upstream_image = source.with_name("thumbnail.png")
    output = require_path(step.output.db, "output bundle")
    image = require_path(step.output.image, "output thumbnail")
    output.parent.mkdir(parents=True)
    previous_bundle, previous_thumbnail = b"previous bundle", b"previous thumbnail"
    output.write_bytes(previous_bundle)
    image.write_bytes(previous_thumbnail)
    original_bundle = source.read_bytes()
    module = None
    save_data = Mock()
    render_thumbnail = thumbnail_renderer(b"fresh")
    if live_module:
        module = EccDbModule()
        assert module.load_data(source)
        save_data.side_effect = module.save_data
        monkeypatch.setattr(module, "save_data", save_data)

    copyfile = shutil.copyfile

    def replace_with_same_times(path, data):
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(data)
        shutil.copystat(path, replacement)
        replacement.replace(path)

    def copy_with_producer_change(src, dst):
        if src != upstream_image:
            return copyfile(src, dst)
        if change == "source":
            # Keep the TOC and mtime intact to exercise source identity on both paths.
            replace_with_same_times(source, original_bundle)
        elif change == "thumbnail":
            # A different inode can still pass the producer's mtime bounds.
            replace_with_same_times(upstream_image, b"replaced")
        elif change == "republish":
            database = database_type().create_empty()
            database.netlist.create_net("replacement")
            database.write_binary(source, codec=geometry_snapshot_codec(workspace))
            upstream_image.write_bytes(b"new thumbnail")
            bind_design_producer(step, DesignFiles(db=source))
        elif change == "copy_error":
            dst.write_bytes(b"partial thumbnail")
            raise OSError("copy failed")
        return copyfile(src, dst)

    copy = Mock(side_effect=copy_with_producer_change)
    monkeypatch.setattr(snapshot.shutil, "copyfile", copy)

    published = save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)

    assert [call.args[0] for call in copy.call_args_list] == (
        [upstream_image] if live_module else [source, upstream_image]
    )
    assert published == (live_module or change is None)
    if published:
        assert (output.read_bytes(), image.read_bytes()) == (
            original_bundle,
            b"upstream" if change is None else b"fresh",
        )
    else:
        assert (output.read_bytes(), image.read_bytes()) == (previous_bundle, previous_thumbnail)
    save_data.assert_not_called()
    assert render_thumbnail.call_count == int(live_module and change is not None)


@pytest.mark.parametrize("publish_fails", [False, True])
def test_snapshot_backs_up_outputs_without_hard_links(
    published_snapshot, monkeypatch, publish_fails
):
    workspace, step, source = published_snapshot
    output = require_path(step.output.db, "output bundle")
    image = require_path(step.output.image, "output thumbnail")
    image_target = output.parent / "previous.png"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"previous bundle")
    output.chmod(0o750)
    os.utime(output, ns=(1_000_000_001, 1_000_000_001))
    original = output.stat()
    image_target.write_bytes(b"previous thumbnail")
    image.symlink_to(image_target.name)
    extra = output.with_name("checked.def")
    staged_extra = source.with_name("staged.def")
    staged_extra.write_bytes(b"checked DEF")
    monkeypatch.setattr(os, "link", Mock(side_effect=PermissionError(errno.EPERM, "link denied")))

    if publish_fails:
        replace_path = Path.replace

        def fail_extra_publish(path, target):
            if target == extra:
                assert not image.is_symlink()
                assert (output.read_bytes(), image.read_bytes()) == (
                    source.read_bytes(),
                    b"upstream",
                )
                raise PermissionError("publish failed")
            return replace_path(path, target)

        monkeypatch.setattr(Path, "replace", fail_extra_publish)
        with pytest.raises(PermissionError, match="publish failed"):
            save_eccdb_snapshot(
                workspace, step, None, reuse_inputs=True, extra_outputs=((staged_extra, extra),)
            )
        assert (output.read_bytes(), os.readlink(image)) == (b"previous bundle", image_target.name)
        restored = output.stat()
        assert (restored.st_mode & 0o777, restored.st_mtime_ns) == (
            original.st_mode & 0o777,
            original.st_mtime_ns,
        )
        assert not extra.exists()
    else:
        assert save_eccdb_snapshot(
            workspace, step, None, reuse_inputs=True, extra_outputs=((staged_extra, extra),)
        )
        assert not image.is_symlink()
        assert (output.read_bytes(), image.read_bytes(), extra.read_bytes()) == (
            source.read_bytes(),
            b"upstream",
            b"checked DEF",
        )
    assert image_target.read_bytes() == b"previous thumbnail"


def test_thumbnail_is_staged_in_its_new_destination_parent(tmp_path, monkeypatch):
    output = SimpleNamespace(
        db=tmp_path / "output" / "design.edb",
        image=tmp_path / "other" / "nested" / "thumbnail.png",
    )
    step = SimpleNamespace(name="routing", output=output)

    def save_data(path, *, codec):
        path.write_bytes(b"bundle")

    def render_thumbnail(bundle, path):
        assert bundle.read_bytes() == b"bundle"
        assert path.parent.parent == output.image.parent
        path.write_bytes(b"thumbnail")
        return True

    monkeypatch.setattr(snapshot, "render_thumbnail", render_thumbnail)
    module = SimpleNamespace(save_data=save_data)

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
    tmp_path, step_name, image_state, thumbnail_renderer
):
    eccdb = import_module("ecc_tools_bin.ecc_py").eccdb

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
    module = EccDbModule()
    assert module.load_data(bundle)
    render_thumbnail = thumbnail_renderer(b"fresh")
    step = build_step(workspace, step_name, None, None, bundle)
    if image_state != "unverified":
        bind_design_producer(step, DesignFiles(db=bundle))
    if image_state == "replaced":
        publication = (upstream.parent / "rsp.json").stat().st_mtime_ns
        os.utime(image, ns=(publication + 1, publication + 1))

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    assert step.output.image is not None
    assert step.output.db is not None
    # Removing the upstream DRC pack changes the LVS database revision.
    if image_state != "published" or step_name == "lvs":
        render_thumbnail.assert_called_once()
        assert step.output.image.read_bytes() == b"fresh"
    else:
        render_thumbnail.assert_not_called()
        assert step.output.image.read_bytes() == image.read_bytes()
    assert bool(database_type().open_binary(step.output.db).packs.drc_violations()) == (
        step_name == "drc"
    )
    assert database_type().open_binary(bundle).packs.drc_violations()


@pytest.mark.parametrize(
    ("has_violations", "reuse_inputs"), [(False, False), (True, False), (True, True)]
)
def test_legacy_snapshot_clears_violations_without_creating_a_drc_pack(
    tmp_path, monkeypatch, has_violations, reuse_inputs
):
    eccdb = import_module("ecc_tools_bin.ecc_py").eccdb

    workspace = Workspace(directory=tmp_path)
    workspace.parameters.data["geometry"] = {"snapshot": False}
    database = database_type().create_empty()
    if has_violations:
        database.packs.add_drc_violation(eccdb.Rect(1, 1, 2, 2), "Spacing", "M1")
    module = EccDbModule(database)
    source = None
    if reuse_inputs:
        source = tmp_path / "source.edb"
        database.write_binary(source, codec=geometry_snapshot_codec(workspace))
        assert PACK_DRC_POD in inspect_binary_v3(source).chunks
        assert module.load_data(source)
    step = build_step(workspace, "lvs", None, None, source)
    packs = module.eccdb_database.packs
    clear_violations = packs.clear_drc_violations

    def legacy_clear():
        clear_violations()

    clear = Mock(side_effect=legacy_clear)
    get_violations = Mock(wraps=packs.drc_violations)
    with monkeypatch.context() as patch:
        patch.setattr(type(packs), "clear_drc_violations", clear)
        patch.setattr(type(packs), "drc_violations", get_violations)
        assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=reuse_inputs)

    assert clear.call_args_list == [call(detach=True)] + ([call()] if has_violations else [])
    assert get_violations.call_args_list == ([] if reuse_inputs else [call()])
    output = require_path(step.output.db, "output bundle")
    assert not database_type().open_binary(output).packs.drc_violations()
    if not has_violations:
        assert PACK_DRC_POD not in inspect_binary_v3(output).chunks


@pytest.mark.parametrize(
    "change", [None, "before_copy", "during_copy", "different_toc", "bad_toc", "copy_error"]
)
def test_snapshot_rechecks_source_identity_and_staged_toc(
    tmp_path, monkeypatch, change, thumbnail_renderer
):
    source = tmp_path / "routing_ecc" / "output" / "design.edb"
    upstream_image = source.with_name("thumbnail.png")
    source.parent.mkdir(parents=True)
    replacement = tmp_path / "replacement.edb"
    output = tmp_path / "output" / "design.edb"
    image = tmp_path / "output" / "thumbnail.png"
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, "sta", None, None, source)
    step.output.db = output
    step.output.image = image
    codec = geometry_snapshot_codec(workspace)
    database = database_type().create_empty()
    database.netlist.create_net("loaded")
    database.write_binary(source, codec=codec)
    upstream_image.write_bytes(b"thumbnail")
    bind_design_producer(step, DesignFiles(db=source))
    module = EccDbModule()
    assert module.load_data(source)
    save_data = Mock(wraps=module.save_data)
    monkeypatch.setattr(module, "save_data", save_data)
    render_thumbnail = thumbnail_renderer(b"fresh")
    if change == "during_copy":
        # Keep the TOC identical so only the second identity check catches the replacement.
        replacement.write_bytes(source.read_bytes())
    else:
        database.netlist.create_net("replacement")
        database.write_binary(replacement, codec=codec)

    copyfile = shutil.copyfile

    def copy_source(src, dst):
        if src != source:
            return copyfile(src, dst)
        if change == "during_copy":
            replacement.replace(src)
        if change == "copy_error":
            raise OSError("copy failed")
        if change == "bad_toc":
            return dst.write_bytes(b"truncated")
        return copyfile(replacement if change == "different_toc" else src, dst)

    copy = Mock(side_effect=copy_source)
    monkeypatch.setattr(snapshot.shutil, "copyfile", copy)
    monkeypatch.setattr(snapshot, "link_or_copy_atomic", copy)
    if change == "before_copy":
        replacement.replace(source)
        upstream_image.write_bytes(b"replacement thumbnail")
        bind_design_producer(step, DesignFiles(db=source))

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    expected_sources = [] if change == "before_copy" else [source]
    if change is None:
        expected_sources.append(upstream_image)
    assert [call.args[0] for call in copy.call_args_list] == expected_sources
    assert save_data.call_count == (0 if change is None else 1)
    assert render_thumbnail.call_count == (0 if change is None else 1)
    assert image.read_bytes() == (b"thumbnail" if change is None else b"fresh")
    assert [net["name"] for net in database_type().open_binary(output).netlist.nets()] == ["loaded"]


@pytest.mark.parametrize("replace_source", [False, True])
def test_snapshot_rewrites_bundle_when_codec_changes(
    tmp_path, monkeypatch, replace_source, thumbnail_renderer
):
    source = tmp_path / "routing_ecc" / "output" / "design.edb"
    source.parent.mkdir(parents=True)
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, "sta", None, None, source)
    output = require_path(step.output.db, "output bundle")
    image = require_path(step.output.image, "output thumbnail")
    database = database_type().create_empty()
    database.write_binary(source, codec=geometry_snapshot_codec(workspace))
    source.with_name("thumbnail.png").write_bytes(b"thumbnail")
    bind_design_producer(step, DesignFiles(db=source))
    module = EccDbModule()
    assert module.load_data(source)
    render_thumbnail = thumbnail_renderer(b"fresh")
    workspace.parameters.data["geometry"] = {"snapshot_codec": "none"}
    if replace_source:
        save_data = module.save_data

        def replace_source_then_save(path, *, codec):
            replacement = source.with_name("replacement.edb")
            replacement.write_bytes(source.read_bytes())
            replacement.replace(source)
            return save_data(path, codec=codec)

        monkeypatch.setattr(module, "save_data", replace_source_then_save)

    assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
    assert {entry.codec for entry in inspect_binary_v3(output).chunks.values()} == {0}
    assert output.read_bytes() != source.read_bytes()
    assert render_thumbnail.call_count == int(replace_source)
    assert image.read_bytes() == (b"fresh" if replace_source else b"thumbnail")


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


@pytest.mark.parametrize(
    "corruption", ["chunk", "stride", "wrong_revision", "raw_bytes", "truncated"]
)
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
    elif corruption == "wrong_revision":
        tech_entry = next(
            offset
            for offset in range(toc_offset, toc_offset + count * 40, 40)
            if struct.unpack_from("<I", data, offset)[0] == 0x1001
        )
        struct.pack_into("<H", data, tech_entry + 6, 0)
    elif corruption == "raw_bytes":
        struct.pack_into("<Q", data, toc_offset + 32, 0)
    elif corruption == "truncated":
        data.pop()
    source.write_bytes(data)
    assert not save_eccdb_snapshot(workspace, step, None, reuse_inputs=True)
    assert output.read_bytes() == b"previous snapshot"


@pytest.mark.parametrize("codec", ["none", "zlib", "zstd"])
def test_reuse_empty_layout_tables(tmp_path, codec):
    workspace = Workspace(directory=tmp_path)
    workspace.parameters.data["geometry"] = {"snapshot": False, "snapshot_codec": codec}
    source = tmp_path / "empty.edb"
    database_type().create_empty().write_binary(source, codec=codec)
    step = build_step(workspace, "sta", None, None, source)
    assert save_eccdb_snapshot(workspace, step, None, reuse_inputs=True)
    assert require_path(step.output.db, "bundle").read_bytes() == source.read_bytes()


@pytest.fixture
def path_viewer(tmp_path, monkeypatch):
    viewer = tmp_path / "binaries" / "chip-viewer-native"
    viewer.parent.mkdir()
    monkeypatch.delenv("ECOS_CHIP_VIEWER_BIN", raising=False)
    monkeypatch.delenv("ECOS_ELECTRON_RESOURCES_PATH", raising=False)
    monkeypatch.setenv("PATH", str(viewer.parent))

    def install(options, render):
        viewer.write_text(
            f'#!/bin/sh\nif [ "$1" = "--help" ]; then echo "{options}"; exit 0; fi\n{render}\n'
        )
        viewer.chmod(0o755)
        return viewer

    return install


@pytest.mark.parametrize("options", [None, "--manifest", "--eccdb", "--write-thumbnail"])
def test_standalone_snapshot_removes_stale_preview(published_snapshot, path_viewer, options):
    workspace, step, source = published_snapshot
    output = require_path(step.output.db, "bundle")
    image = require_path(step.output.image, "thumbnail")
    output.parent.mkdir(parents=True)
    image.write_bytes(b"stale")
    if options:
        path_viewer(options, "exit 2")
    module = EccDbModule()
    assert module.load_data(source)
    assert save_eccdb_snapshot(workspace, step, module)
    assert database_type().open_binary(output).info()
    assert not image.exists()


def test_eccdb_thumbnail_uses_compatible_path_viewer(tmp_path, path_viewer):
    path_viewer("--eccdb --write-thumbnail", 'printf preview > "$4"')
    image = tmp_path / "thumbnail.png"
    assert snapshot.render_thumbnail(tmp_path / "design.edb", image)
    assert image.read_bytes() == b"preview"


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("viewer removed"),
        subprocess.CalledProcessError(2, ["viewer", "--help"]),
        subprocess.TimeoutExpired(["viewer", "--help"], 5),
    ],
)
def test_unavailable_path_viewer_help_skips_thumbnail(tmp_path, path_viewer, monkeypatch, error):
    path_viewer("--eccdb --write-thumbnail", "exit 2")
    monkeypatch.setattr(subprocess, "check_output", Mock(side_effect=error))
    assert not snapshot.render_thumbnail(tmp_path / "design.edb", tmp_path / "thumbnail.png")


@pytest.mark.parametrize("source", ["ECOS_CHIP_VIEWER_BIN", "ECOS_ELECTRON_RESOURCES_PATH", "PATH"])
def test_eccdb_thumbnail_propagates_render_errors(tmp_path, path_viewer, monkeypatch, source):
    options = "--eccdb --write-thumbnail" if source == "PATH" else "--manifest"
    viewer = path_viewer(options, "exit 2")
    if source != "PATH":
        monkeypatch.setenv(source, str(viewer if source == "ECOS_CHIP_VIEWER_BIN" else tmp_path))
    with pytest.raises(subprocess.CalledProcessError):
        snapshot.render_thumbnail(tmp_path / "design.edb", tmp_path / "thumbnail.png")


@pytest.mark.parametrize("fail", [False, True])
def test_native_thumbnail_from_copied_bundle(published_snapshot, monkeypatch, fail):
    workspace, step, source = published_snapshot
    output = require_path(step.output.db, "bundle")
    image = require_path(step.output.image, "thumbnail")
    output.parent.mkdir(parents=True)
    output.write_bytes(b"previous")
    image.write_bytes(b"stale")
    source.with_name("thumbnail.png").unlink()
    module = EccDbModule()
    assert module.load_data(source)
    monkeypatch.setattr(
        module, "save_data", Mock(side_effect=AssertionError("should copy the upstream layout"))
    )
    monkeypatch.setenv("ECOS_CHIP_VIEWER_BIN", "viewer path")
    monkeypatch.setenv("LD_LIBRARY_PATH", "cli-libraries")

    def run(args, *, env, check):
        viewer, flag, staged, option, png = args
        assert (str(viewer), flag, option) == ("viewer path", "--eccdb", "--write-thumbnail")
        assert staged != output and staged.read_bytes() == source.read_bytes()
        assert env["ECOS_CHIP_VIEWER_CACHE_DIR"] == "" and "LD_LIBRARY_PATH" not in env
        assert check
        if not fail:
            png.write_bytes(b"preview")

    monkeypatch.setattr("chipcompiler.tools.chip_viewer.subprocess.run", run)
    if fail:
        with pytest.raises(RuntimeError, match="did not produce"):
            save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
        assert (output.read_bytes(), image.read_bytes()) == (b"previous", b"stale")
    else:
        assert save_eccdb_snapshot(workspace, step, module, reuse_inputs=True)
        assert (output.read_bytes(), image.read_bytes()) == (source.read_bytes(), b"preview")
