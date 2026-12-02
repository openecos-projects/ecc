import os
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.handshake import DesignFiles
from chipcompiler.tools import eda, lec_layout
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.geometry_display import begin
from chipcompiler.tools.registry import load_builder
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

    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    monkeypatch.setattr(eda, "_run_step", lambda *_: True)
    assert eda.run_step(workspace, step, module)
    module.def_save.assert_called_once_with(
        def_path=step.directory / "output/gcd_post_route_lec.def.gz"
    )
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
    create.return_value.save_data.return_value = False
    assert not lec_layout.save_checked_layout(workspace, step)
    create.return_value.close.assert_called_once()
    logger.warning.assert_called_once()


@pytest.mark.parametrize(
    ("image_requested", "copy_fails"), [(False, False), (True, False), (True, True)]
)
def test_checked_layout_copies_existing_bundle(tmp_path, monkeypatch, image_requested, copy_fails):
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

    if copy_fails:
        from chipcompiler.tools.ecc import artifact_reuse

        for output in outputs:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"previous artifact")
        copy = Mock(side_effect=OSError("DEF copy failed"))
        monkeypatch.setattr(artifact_reuse.shutil, "copyfile", copy)
        assert not lec_layout.save_checked_layout(workspace, step)
        assert copy.call_args.args[0] == definition
        assert [output.read_bytes() for output in outputs] == [b"previous artifact"] * len(outputs)
        create.assert_not_called()
        return

    assert lec_layout.save_checked_layout(workspace, step)
    create.assert_not_called()
    for source, output in zip(sources, outputs, strict=True):
        assert output.read_bytes() == source.read_bytes()
        assert output.stat().st_ino != source.stat().st_ino
        assert output.stat().st_mtime_ns >= started_ns
        assert source.stat().st_mtime_ns == 1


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
    module = Mock()
    module.loaded_from_bundle.return_value = True
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    create = Mock(return_value=module)
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    create.assert_called_once()
    assert create.call_args.args[1].input.db == bundle
    output_def = step.output.dir / "gcd_post_route_lec.def.gz"
    if verified_def:
        module.def_save.assert_not_called()
        assert output_def.read_bytes() == definition.read_bytes()
    else:
        module.def_save.assert_called_once_with(def_path=output_def)
    module.save_data.assert_not_called()
    module.render_thumbnail_png.assert_called_once()
    module.close.assert_called_once()
    assert step.output.image.read_bytes() == b"PNG"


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
    module.save_data.side_effect = lambda path, **_: path.write_bytes(b"DEF snapshot")
    module.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")
    create = Mock(side_effect=[lec_layout.EccDesignReadError("corrupt bundle"), module])
    monkeypatch.setattr(lec_layout, "create_db_engine", create)

    assert lec_layout.save_checked_layout(workspace, step)
    assert [(call.args[1].input.db, call.args[1].input.def_) for call in create.call_args_list] == [
        (bundle, definition),
        (None, definition),
    ]
    assert step.output.db.read_bytes() == b"DEF snapshot"
    assert step.output.image.read_bytes() == b"PNG"
    module.close.assert_called_once()
