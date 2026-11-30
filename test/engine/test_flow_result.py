import json

import pytest

from chipcompiler.data import EccOutput, EccStep, StepEnum, ToolName, Workspace
from chipcompiler.engine import EngineFlow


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

    assert EngineFlow(workspace).check_step_result(step) is accepted
