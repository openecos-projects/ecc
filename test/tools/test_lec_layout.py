from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.tools import eda, lec_layout
from chipcompiler.tools.registry import load_builder
from test.geometry_fixture import write_manifest


@pytest.mark.parametrize("tool", ["kepler_formal"])
def test_checked_layout_is_owned_by_each_lec_step_and_does_not_change_flow_inputs(
    tmp_path, tool, monkeypatch
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    source = tmp_path / "filler_ecc/output/gcd_filler.def.gz"
    step = load_builder(tool).build_step(workspace, "post_route_lec", source, None)
    assert step.input.def_ == source
    assert step.output.def_ is None  # Still a checker, not a new physical-chain producer.
    module = Mock()

    def save(*, output_dir, thumbnail_path):
        assert Path(output_dir) == step.directory / "output/geometry"
        assert Path(thumbnail_path) == step.output.image
        write_manifest(Path(output_dir))
        return True

    module.geometry_snapshot_save.side_effect = save
    monkeypatch.setattr(eda, "_run_step", lambda *_: True)
    assert eda.run_step(workspace, step, module)
    module.def_save.assert_called_once_with(
        def_path=step.directory / "output/gcd_post_route_lec.def.gz"
    )
    module.close.assert_not_called()
    from chipcompiler.replay.results import collect_results

    results = collect_results(step, tmp_path / "attempt", 0, tmp_path)
    assert results["shared_geometry"]["manifest"] == "geometry.manifest"


@pytest.mark.parametrize("lazy", [False, True])
def test_checked_layout_requires_def_and_honors_display_policy(tmp_path, lazy):
    from chipcompiler.tools.geometry import read_headless

    logger = Mock()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"), logger=logger)
    workspace.parameters.data.update(
        {
            "geometry": {"mode": "lazy" if lazy else "eager"},
            "skip_display_plots": True,
        }
    )
    step = load_builder("kepler_formal").build_step(
        workspace, "post_route_lec", tmp_path / "seed.def", None
    )
    manifest = step.directory / "output/geometry/geometry.manifest"
    manifest.parent.mkdir(parents=True)
    marker = manifest.with_name("headless.json")
    marker.write_text("stale")
    module = Mock()
    module.def_save.return_value = False
    assert not lec_layout.save_checked_layout(workspace, step, module)
    module.geometry_snapshot_save.assert_not_called()
    logger.warning.assert_called_once()
    module.def_save.side_effect = lambda def_path: def_path.write_bytes(b"checked")
    module.geometry_snapshot_save.side_effect = lambda **kw: write_manifest(kw["output_dir"])
    assert lec_layout.save_checked_layout(workspace, step, module)
    module.thumbnail_save.assert_not_called()
    if lazy:
        module.geometry_snapshot_save.assert_not_called()
        data = read_headless(manifest, step=step.name)
        assert data is not None
        assert (step.directory / "output" / data["def"]).read_bytes() == b"checked"
        assert not manifest.exists()
    else:
        module.geometry_snapshot_save.assert_called_once_with(
            output_dir=manifest.parent, thumbnail_path=None
        )
        assert not marker.exists()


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
    create.return_value.geometry_snapshot_save.return_value = False
    assert not lec_layout.save_checked_layout(workspace, step)
    create.return_value.close.assert_called_once()
    logger.warning.assert_called_once()
