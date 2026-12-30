import json
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccOutput, EccStep, StepEnum, ToolName, Workspace
from chipcompiler.engine import EngineFlow
from chipcompiler.tools.ecc.harden_layout import save_harden_layout


@pytest.mark.parametrize(("engine", "accepted"), [("eccdb", False), ("openroad", True)])
def test_placement_result_requires_bundle_only_for_eccdb(tmp_path, engine, accepted):
    config = tmp_path / "dreamplace.json"
    config.write_text(json.dumps({"place_io_engine": engine}))
    workspace = Workspace(directory=tmp_path, config={"dreamplace": config})
    output = EccOutput(
        def_=tmp_path / "design.def",
        verilog=tmp_path / "design.v",
        db=tmp_path / "design.edb",
    )
    step = EccStep(name=StepEnum.PLACEMENT.value, tool=ToolName.DREAMPLACE, output=output)
    (tmp_path / "design.def").touch()
    (tmp_path / "design.v").touch()

    flow = EngineFlow(workspace)
    assert flow.check_step_result(step) is accepted
    output.geometry_manifest = tmp_path / "geometry" / "geometry.manifest"
    (tmp_path / "design.edb").write_bytes(b"published")
    assert flow.check_step_result(step)


@pytest.mark.parametrize("required", ["lef", "lib", "gds"])
def test_harden_accepts_degraded_snapshot_but_requires_views(tmp_path, required):
    views = {kind: tmp_path / f"design.{kind}" for kind in ("lef", "lib", "gds")}
    for path in views.values():
        path.write_bytes(b"published")
    bundle = tmp_path / "design.edb"
    bundle.write_bytes(b"previous attempt")
    output = EccOutput(db=bundle, lef=views["lef"], lib=views["lib"], gds=views["gds"])
    step = EccStep(name=StepEnum.HARDEN.value, tool=ToolName.ECC, output=output)
    workspace = Workspace(directory=tmp_path)
    flow = EngineFlow(workspace)
    native = Mock()
    native.save_data.return_value = False

    assert not save_harden_layout(workspace, step, native)
    assert workspace._runtime_publication_degraded is True
    native.save_data.assert_called_once()
    assert not bundle.exists()
    assert flow.check_step_result(step)
    views[required].write_bytes(b"")
    assert not flow.check_step_result(step)
    views[required].unlink()
    assert not flow.check_step_result(step)
