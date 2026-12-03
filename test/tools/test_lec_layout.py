import gzip
import os
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.tools import eda, lec_layout
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.geometry_display import begin
from chipcompiler.tools.registry import load_builder
from chipcompiler.utility.path import file_identity, require_path
from test.flow_fixture import bind_design_producer


@pytest.mark.parametrize("tool", ["kepler_formal"])
def test_checked_layout_is_owned_by_each_lec_step_and_does_not_change_flow_inputs(
    tmp_path, tool, monkeypatch
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    source = tmp_path / "filler_ecc/output/gcd_filler.def.gz"
    step = load_builder(tool).build_step(workspace, "post_route_lec", source, None)
    assert step.input.def_ == source
    assert step.output.def_ is None
    module = Mock()

    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"DEF")
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    monkeypatch.setattr(eda, "_run_step", lambda *_: True)
    assert eda.run_step(workspace, step, module)
    module.def_save.assert_called_once()
    assert (step.directory / "output/gcd_post_route_lec.def.gz").read_bytes() == b"DEF"
    module.close.assert_not_called()
    from chipcompiler.replay.results import collect_results

    results = collect_results(step, tmp_path / "attempt", 0, tmp_path)
    assert step.output.db == step.directory / "output/design.edb"
    assert step.output.db.read_bytes() == b"EDB"
    assert step.output.image == step.directory / "output/thumbnail.png"
    assert step.output.image.read_bytes() == b"PNG"
    assert results["shared_geometry"]["manifest"] == "design.edb"


def test_no_physical_input_and_export_failure_do_not_change_proof(tmp_path, monkeypatch):
    logger = Mock()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"), logger=logger)
    builder = load_builder("kepler_formal")
    create = Mock()
    monkeypatch.setattr(lec_layout, "create_db_engine", create)
    step = builder.build_step(workspace, "post_route_lec", None, None)
    assert not lec_layout.save_checked_layout(workspace, step)
    create.assert_not_called()
    step = builder.build_step(workspace, "post_route_lec", tmp_path / "input.def", None)
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    output_def.parent.mkdir(parents=True)
    output_def.write_bytes(b"previous DEF")
    module = create.return_value
    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
    module.save_data.return_value = False
    assert not lec_layout.save_checked_layout(workspace, step)
    assert output_def.read_bytes() == b"previous DEF"
    module.close.assert_called_once()
    logger.warning.assert_called_once()


@pytest.mark.parametrize("image_requested", [False, True])
def test_checked_layout_copies_existing_bundle(tmp_path, monkeypatch, image_requested):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.parameters.data["geometry"] = {"snapshot": image_requested}
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle = upstream / "design.edb"
    database_type().create_empty().write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    definition = upstream / "gcd.def.gz"
    definition.write_bytes(b"DEF")
    thumbnail = upstream / "thumbnail.png"
    if image_requested:
        thumbnail.write_bytes(b"PNG")
    builder = load_builder("kepler_formal")
    step = builder.build_step(
        workspace, "post_route_lec", definition, upstream / "gcd.v.gz", str(bundle)
    )
    started_ns = begin(step)
    sources = [bundle, definition]
    outputs = [step.output.db, step.output.dir / "gcd_post_route_lec.def.gz"]
    if image_requested:
        sources.append(thumbnail)
        outputs.append(step.output.image)
    else:
        assert step.output.image is None
    for path in sources:
        os.utime(path, ns=(1, 1))
    (upstream.parent / "subflow.json").touch()
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))
    for name in ("def_save", "save_data", "render_thumbnail_png"):
        monkeypatch.setattr(EccDbModule, name, Mock(side_effect=AssertionError(name)))
    create = Mock(side_effect=AssertionError("The source bundle can be copied directly"))
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    create.assert_not_called()
    for source, output in zip(sources, outputs, strict=True):
        assert output.read_bytes() == source.read_bytes()
        assert output.stat().st_ino != source.stat().st_ino
        assert output.stat().st_mtime_ns >= started_ns
        assert source.stat().st_mtime_ns == 1


@pytest.mark.parametrize("deleted_before", ["stat", "copy"])
def test_checked_layout_loads_bundle_when_reusable_def_is_deleted(
    tmp_path, monkeypatch, deleted_before
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.parameters.data["geometry"] = {"snapshot": False}
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    lef = tmp_path / "tech.lef"
    lef.write_text("VERSION 5.8 ;\nUNITS\n DATABASE MICRONS 1000 ;\nEND UNITS\nEND LIBRARY\n")
    plain_def = tmp_path / "gcd.def"
    plain_def.write_text(
        "VERSION 5.8 ;\nDESIGN gcd ;\nUNITS DISTANCE MICRONS 1000 ;\n"
        "DIEAREA ( 0 0 ) ( 1000 1000 ) ;\nEND DESIGN\n"
    )
    bundle = upstream / "design.edb"
    database_type().open_lef_def([lef], plain_def).write_binary(
        bundle, codec=geometry_snapshot_codec(workspace)
    )
    definition = upstream / "gcd.def.gz"
    definition.write_bytes(gzip.compress(plain_def.read_bytes()))
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))

    copyfile = shutil.copyfile

    def stat_after_delete(path):
        assert path == definition
        definition.unlink()
        return file_identity(path)

    def copy_after_delete(src, dst):
        if src == definition:
            definition.unlink()
        return copyfile(src, dst)

    if deleted_before == "stat":
        monkeypatch.setattr(lec_layout, "file_identity", stat_after_delete)
    else:
        monkeypatch.setattr(shutil, "copyfile", copy_after_delete)
    create = Mock(wraps=lec_layout.create_db_engine)
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    assert not definition.exists()
    create.assert_called_once()
    assert create.call_args.args[1].input.db == bundle
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    output_db = require_path(step.output.db, "checked bundle")
    assert b"DESIGN gcd ;" in gzip.decompress(output_def.read_bytes())
    assert output_db.read_bytes() == bundle.read_bytes()


@pytest.mark.parametrize("verified_def", [False, True])
def test_checked_layout_refreshes_unverified_exports(tmp_path, monkeypatch, verified_def):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle = upstream / "design.edb"
    database_type().create_empty().write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    definition = upstream / "gcd.def.gz"
    definition.write_bytes(b"DEF")
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    if verified_def:
        bind_design_producer(step, DesignFiles(db=bundle, def_=definition))
    thumbnail = upstream / "thumbnail.png"
    thumbnail.write_bytes(b"unverified thumbnail")
    published_ns = (upstream.parent / "rsp.json").stat().st_mtime_ns if verified_def else 1
    os.utime(thumbnail, ns=(published_ns + 1, published_ns + 1))
    step.output.dir.mkdir(parents=True, exist_ok=True)
    module = Mock()
    module.loaded_from_bundle.return_value = True
    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    create = Mock(return_value=module)
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    create.assert_called_once()
    assert create.call_args.args[1].input.db == bundle
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    module.def_save.assert_called_once()
    module.save_data.assert_not_called()
    module.render_thumbnail_png.assert_called_once()
    module.close.assert_called_once()
    assert (
        output_def.read_bytes(),
        step.output.db.read_bytes(),
        step.output.image.read_bytes(),
    ) == (
        b"fresh DEF",
        bundle.read_bytes(),
        b"PNG",
    )


def test_checked_layout_retries_with_def_after_rejecting_corrupt_bundle(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle = upstream / "design.edb"
    definition = upstream / "gcd.def.gz"
    bundle.write_bytes(b"corrupt")
    definition.write_bytes(b"DEF")
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))

    module = Mock()
    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"DEF snapshot")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    create = Mock(side_effect=[lec_layout.EccDesignReadError("corrupt bundle"), module])
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    assert [(call.args[1].input.db, call.args[1].input.def_) for call in create.call_args_list] == [
        (bundle, definition),
        (None, definition),
    ]
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    module.def_save.assert_called_once()
    assert (
        output_def.read_bytes(),
        step.output.db.read_bytes(),
        step.output.image.read_bytes(),
    ) == (
        b"fresh DEF",
        b"DEF snapshot",
        b"PNG",
    )
    module.close.assert_called_once()


@pytest.mark.parametrize("image_requested", [False, True])
@pytest.mark.parametrize("db_load_fails", [False, True])
def test_checked_layout_checks_def_replacement_before_publish(
    tmp_path, monkeypatch, image_requested, db_load_fails
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.parameters.data["geometry"] = {"snapshot": image_requested}
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle = upstream / "design.edb"
    database_type().create_empty().write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    definition = upstream / "gcd.def.gz"
    definition.write_bytes(b"first DEF")
    thumbnail = upstream / "thumbnail.png"
    thumbnail.write_bytes(b"first PNG")
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))

    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    output_db = require_path(step.output.db, "checked bundle")
    output_image = output_def.with_name("thumbnail.png")
    previous = {
        output_def: b"previous checked DEF",
        output_db: b"previous bundle",
        output_image: b"previous thumbnail",
    }
    output_def.parent.mkdir(parents=True)
    for path, content in previous.items():
        path.write_bytes(content)
    previous_identities = [file_identity(path) for path in previous]
    replacement = tmp_path / "replacement.def.gz"
    replacement.write_bytes(b"newer DEF")
    shutil.copystat(definition, replacement)
    copyfile = shutil.copyfile

    def replace_def_during_snapshot(src, dst):
        copied = copyfile(src, dst)
        if src == (thumbnail if image_requested else bundle):
            replacement.replace(definition)
        return copied

    module = Mock()
    module.loaded_from_bundle.return_value = False
    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"fresh snapshot")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"fresh PNG")
    create = Mock(return_value=None if db_load_fails else module)
    monkeypatch.setattr(lec_layout, "create_db_engine", create)
    monkeypatch.setattr(shutil, "copyfile", replace_def_during_snapshot)

    assert lec_layout.save_checked_layout(workspace, step) is not db_load_fails
    assert not replacement.exists()
    create.assert_called_once()
    if db_load_fails:
        assert {path: path.read_bytes() for path in previous} == previous
        assert [file_identity(path) for path in previous] == previous_identities
        return

    module.def_save.assert_called_once()
    module.close.assert_called_once()
    assert (output_def.read_bytes(), output_db.read_bytes()) == (b"fresh DEF", b"fresh snapshot")
    if image_requested:
        assert output_image.read_bytes() == b"fresh PNG"
    else:
        assert not output_image.exists()


def test_checked_layout_loads_replaced_bundle_after_staging_def(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.parameters.data["geometry"] = {"snapshot": False}
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle, definition = upstream / "input.edb", upstream / "gcd.def.gz"
    database_type().create_empty().write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    definition.write_bytes(b"upstream DEF")
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))
    replacement = tmp_path / "replacement.edb"
    replacement.write_bytes(bundle.read_bytes())
    shutil.copystat(bundle, replacement)
    original_identity = file_identity(bundle)
    copyfile = shutil.copyfile

    def replace_bundle_during_def_copy(src, dst):
        if src == definition:
            replacement.replace(bundle)
        return copyfile(src, dst)

    module = Mock()
    module.loaded_from_bundle.return_value = False
    module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"fresh snapshot")
    create = Mock(return_value=module)
    monkeypatch.setattr(lec_layout, "create_db_engine", create)
    monkeypatch.setattr(shutil, "copyfile", replace_bundle_during_def_copy)

    assert lec_layout.save_checked_layout(workspace, step)
    assert file_identity(bundle) != original_identity
    assert bundle.stat().st_mtime_ns == original_identity[-1]
    create.assert_called_once()
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    output_db = require_path(step.output.db, "checked bundle")
    assert (output_def.read_bytes(), output_db.read_bytes()) == (b"fresh DEF", b"fresh snapshot")


@pytest.mark.parametrize("reuse_inputs", [False, True])
@pytest.mark.parametrize("has_previous_outputs", [False, True])
def test_checked_layout_restores_artifacts_when_def_publish_fails(
    tmp_path, monkeypatch, reuse_inputs, has_previous_outputs
):
    logger = Mock()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"), logger=logger)
    upstream = tmp_path / "filler_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle, definition = upstream / "design.edb", upstream / "gcd.def.gz"
    database_type().create_empty().write_binary(bundle, codec=geometry_snapshot_codec(workspace))
    definition.write_bytes(b"fresh DEF")
    (upstream / "thumbnail.png").write_bytes(b"fresh PNG")
    (upstream.parent / "subflow.json").touch()
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", definition, None, bundle
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition))

    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    output_db = require_path(step.output.db, "checked bundle")
    output_image = require_path(step.output.image, "checked thumbnail")
    outputs = (output_def, output_db, output_image)
    previous = (b"previous DEF", b"previous snapshot", b"previous PNG")
    if has_previous_outputs:
        output_def.parent.mkdir(parents=True)
        for path, data in zip(outputs, previous, strict=True):
            path.write_bytes(data)
    identities = [file_identity(path) for path in outputs] if has_previous_outputs else []

    create = Mock(side_effect=AssertionError("Unexpected live database load"))
    monkeypatch.setattr(lec_layout, "create_db_engine", create)
    module = None
    fresh_bundle = bundle.read_bytes() if reuse_inputs else b"fresh snapshot"
    if not reuse_inputs:
        module = Mock()
        module.def_save.side_effect = lambda *, def_path: def_path.write_bytes(b"fresh DEF")
        module.save_data.side_effect = lambda path, **_: path.write_bytes(fresh_bundle)
        module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"fresh PNG")

    replace_path = Path.replace

    def fail_def_publish(path, target):
        if target == output_def:
            assert path.read_bytes() == b"fresh DEF"
            assert (output_db.read_bytes(), output_image.read_bytes()) == (
                fresh_bundle,
                b"fresh PNG",
            )
            raise PermissionError("DEF publish failed")
        return replace_path(path, target)

    monkeypatch.setattr(Path, "replace", fail_def_publish)

    assert not lec_layout.save_checked_layout(workspace, step, module)
    create.assert_not_called()
    logger.warning.assert_called_once()
    assert str(logger.warning.call_args.args[1]) == "DEF publish failed"
    if has_previous_outputs:
        assert tuple(path.read_bytes() for path in outputs) == previous
        assert [file_identity(path) for path in outputs] == identities
    else:
        assert list(output_def.parent.iterdir()) == []
