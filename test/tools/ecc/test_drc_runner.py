import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccData, EccFeature, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.drc_artifacts import populate_drc_pack
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.execution import physical
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility.path import PathArg


class FakeDrcModule(EccDbModule):
    def __init__(self):
        super().__init__(Mock())
        self.calls = []

    def update_step_paths(self, output_dir: PathArg, feature_dir: PathArg):
        self.calls.append(
            ("update_step_paths", {"output_dir": output_dir, "feature_dir": feature_dir})
        )

    def init_drc(
        self,
        output_dir: PathArg,
        thread_number: int | None = None,
        *,
        therad_number: int | None = None,
    ):
        self.calls.append(("init_drc", {"output_dir": output_dir}))
        self.violation_map = Path(output_dir) / "violation_map.json"

    def run_drc(self) -> bool:
        self.calls.append(("run_drc", {}))
        assert not self.violation_map.exists()
        self.violation_map.write_text("[]")
        return True

    def destroy_drc(self) -> bool:
        self.calls.append(("destroy_drc", {}))
        return True


class FakeSubFlow:
    def __init__(self, **_kwargs):
        pass

    def update_step(self, **_kwargs):
        pass


def test_run_drc_releases_native_resources_before_saving_outputs(tmp_path, monkeypatch):
    data_dir = tmp_path / "drc_ecc" / "data" / "drc"
    data_dir.mkdir(parents=True)
    (data_dir / "violation_map.json").write_text("stale")
    feature_path = tmp_path / "drc.step.json"
    feature_path.write_text("stale")
    step = EccStep(
        name=StepEnum.DRC.value,
        data=EccData(
            dir=tmp_path / "drc_ecc" / "data",
            steps={StepEnum.DRC.value: data_dir},
        ),
        feature=EccFeature(dir=feature_path.parent, step=feature_path),
    )
    workspace = Workspace(directory=tmp_path)
    module = FakeDrcModule()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        ecc_runner,
        "save_data",
        lambda **_kwargs: module.calls.append(("save_data", {})) or True,
    )
    monkeypatch.setattr(
        ecc_runner,
        "save_drc_feature",
        lambda _step, *, violations: module.calls.append(
            ("save_drc_feature", {"violations": violations})
        )
        or True,
    )
    monkeypatch.setattr(
        ecc_runner,
        "run_analysis",
        lambda **_kwargs: module.calls.append(("run_analysis", {})),
    )

    assert ecc_runner.run_drc(workspace, step, module) is True
    assert not feature_path.exists()
    assert ("save_drc_feature", {"violations": []}) in module.calls
    assert [call[0] for call in module.calls] == [
        "update_step_paths",
        "init_drc",
        "run_drc",
        "destroy_drc",
        "save_data",
        "save_drc_feature",
        "run_analysis",
    ]
    assert module.calls[1] == (
        "init_drc",
        {"output_dir": data_dir},
    )


@pytest.mark.parametrize(
    ("failure", "stage"),
    [
        ("pack", EccSubFlowEnum.run_DRC),
        ("snapshot", EccSubFlowEnum.save_data),
        ("feature", EccSubFlowEnum.save_data),
    ],
)
def test_drc_persists_failed_stage(tmp_path, monkeypatch, failure, stage):
    workspace = Workspace(directory=tmp_path)
    step = EccStep(name=StepEnum.DRC.value, data=EccData(steps={"drc": tmp_path}))
    subflow_path = tmp_path / "subflow.json"
    step.subflow.path = subflow_path
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_: FakeDrcModule())
    monkeypatch.setattr(physical, "populate_drc_pack", lambda *_: None if failure == "pack" else [])
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_: failure != "snapshot")
    monkeypatch.setattr(ecc_runner, "save_drc_feature", lambda *_, **kw: failure != "feature")

    assert ecc_runner.run_drc(workspace, step) is False
    stages = json.loads(subflow_path.read_text())["steps"]
    states = {s["name"]: s["state"] for s in stages}
    assert states[stage.value] == StateEnum.Imcomplete.value


@pytest.mark.parametrize(
    ("fields", "expected_indices"),
    [
        ({"net": ["VSS", "sig"]}, [1, 0]),
        ({"net": None}, []),
        ({"net": "VSS"}, None),
        ({"shape": [False, 0, 2, 2, "M1"]}, None),
        ({"required_size": True}, None),
        ({"is_routing": 1}, None),
    ],
)
def test_drc_pack_validates_violations_and_links_special_nets(tmp_path, fields, expected_indices):
    database = Mock()
    database.netlist.nets.return_value = [
        {"name": "sig", "special": False},
        {"name": "VSS", "special": True},
    ]
    step = EccStep(name=StepEnum.DRC.value, data=EccData(steps={"drc": tmp_path}))
    violation = {"type": "spacing", "shape": [0, 0, 2, 2, "M1"], **fields}
    (tmp_path / "violation_map.json").write_text(json.dumps([violation]))

    assert populate_drc_pack(step, EccDbModule(database)) == (
        None if expected_indices is None else [violation]
    )
    if expected_indices is None:
        assert not database.packs.mock_calls
    else:
        assert database.packs.add_drc_violation.call_args.kwargs["net_indices"] == expected_indices
