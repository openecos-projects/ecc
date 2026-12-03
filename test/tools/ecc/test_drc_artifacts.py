import json
from importlib import import_module
from unittest.mock import Mock, call

import pytest

from chipcompiler.data import EccData, EccFeature, EccStep, StepEnum
from chipcompiler.tools.ecc.drc_artifacts import populate_drc_pack, save_drc_feature
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type


def test_save_drc_feature_groups_native_violations_by_rule_and_layer(tmp_path):
    data_dir = tmp_path / "drc_ecc" / "data" / "drc"
    feature_path = tmp_path / "drc_ecc" / "feature" / "drc.step.json"
    data_dir.mkdir(parents=True)
    feature_path.parent.mkdir(parents=True)
    (data_dir / "violation_map.json").write_text(
        json.dumps(
            [
                {"type": "MinimumSpacing", "shape": [1, 2, 3, 4, "MET3"]},
                {"type": "MinimumSpacing", "shape": [5, 6, 7, 8, "MET3"]},
                {"type": "Short", "shape": [9, 10, 11, 12, "MET2"]},
            ]
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.DRC.value,
        data=EccData(steps={StepEnum.DRC.value: data_dir}),
        feature=EccFeature(step=feature_path),
    )

    assert save_drc_feature(step) is True
    assert not (data_dir / "violation_map.json").exists()
    assert feature_path.with_name("drc_violations.json.gz").is_file()
    assert json.loads(feature_path.read_text(encoding="utf-8")) == {
        "drc": {
            "sample_violation": {"rule": "MinimumSpacing", "x": 1, "y": 2, "layer": "MET3"},
            "number": 3,
            "distribution": {
                "MinimumSpacing": {"layers": {"MET3": {"number": 2}}},
                "Short": {"layers": {"MET2": {"number": 1}}},
            },
        },
        "detail_artifact": "feature/drc_violations.json.gz",
    }


@pytest.mark.parametrize("supports_detach", [True, False])
def test_populate_drc_pack_keeps_empty_pack_on_clean_run(tmp_path, supports_detach):
    (tmp_path / "violation_map.json").write_text("[]")
    step = EccStep(name=StepEnum.DRC.value, data=EccData(steps={StepEnum.DRC.value: tmp_path}))
    database = Mock()
    module = EccDbModule(database)
    module.record_clean_drc_pack = Mock(wraps=module.record_clean_drc_pack)
    clear = database.packs.clear_drc_violations
    if not supports_detach:
        clear.side_effect = [TypeError("unexpected keyword argument 'detach'"), None]

    assert populate_drc_pack(step, module) == []
    module.record_clean_drc_pack.assert_called_once_with()
    calls = [call(detach=False)]
    if not supports_detach:
        calls.append(call())
    assert clear.call_args_list == calls
    database.packs.add_drc_violation.assert_not_called()


@pytest.mark.parametrize("clean", [False, True])
def test_populate_drc_pack_replaces_previous_violations(tmp_path, clean):
    database = database_type().create_empty()
    database.netlist.create_net("IN")
    database.netlist.create_net("OUT")
    indices = {net["name"]: index for index, net in enumerate(database.netlist.nets())}
    Rect = import_module("ecc_tools_bin.ecc_py").eccdb.Rect
    database.packs.add_drc_violation(Rect(1, 1, 2, 2), "stale", "M1")
    rows = [
        {"type": "Short", "shape": [1, 2, 3, 4, "M1"], "net": ["IN", "unknown", "OUT"]},
        {
            "type": "CutSpacing",
            "shape": [2, 3, 4, 5, "M1"],
            "layer": "V1",
            "required_size": 20,
            "is_routing": False,
        },
    ]
    (tmp_path / "violation_map.json").write_text(json.dumps([] if clean else rows))
    step = EccStep(name=StepEnum.DRC.value, data=EccData(steps={StepEnum.DRC.value: tmp_path}))

    assert populate_drc_pack(step, EccDbModule(database)) == ([] if clean else rows)

    actual = database.packs.drc_violations()
    for row in actual:
        box = row["bounds"]
        row["bounds"] = (box.ll_x, box.ll_y, box.ur_x, box.ur_y)
    assert actual == (
        []
        if clean
        else [
            {
                "bounds": (1, 2, 3, 4),
                "type": "Short",
                "layer": "M1",
                "net_indices": [indices["IN"], indices["OUT"]],
                "required_size": 0,
                "is_routing": True,
            },
            {
                "bounds": (2, 3, 4, 5),
                "type": "CutSpacing",
                "layer": "V1",
                "net_indices": [],
                "required_size": 20,
                "is_routing": False,
            },
        ]
    )
