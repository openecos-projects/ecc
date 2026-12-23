import json

from chipcompiler.data import EccData, EccFeature, EccStep, StepEnum
from chipcompiler.tools.ecc.drc_artifacts import save_drc_feature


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


def test_save_drc_feature_prefers_native_drc_summary_without_reading_violation_map(tmp_path):
    data_dir = tmp_path / "drc_ecc" / "data" / "drc"
    feature_path = tmp_path / "drc_ecc" / "feature" / "drc.step.json"
    data_dir.mkdir(parents=True)
    feature_path.parent.mkdir(parents=True)
    expected = {
        "drc": {
            "number": 5,
            "distribution": {"Short": {"layers": {"MET1": {"number": 5}}}},
        }
    }
    (data_dir / "drc_summary.json").write_text(json.dumps(expected), encoding="utf-8")
    # Malformed violation_map proves summary fast-path does not parse violation_map.json.
    (data_dir / "violation_map.json").write_text("{not-json", encoding="utf-8")
    step = EccStep(
        name=StepEnum.DRC.value,
        data=EccData(steps={StepEnum.DRC.value: data_dir}),
        feature=EccFeature(step=feature_path),
    )

    assert save_drc_feature(step) is True
    assert not (data_dir / "violation_map.json").exists()
    assert feature_path.with_name("drc_violations.json.gz").is_file()
    assert json.loads(feature_path.read_text(encoding="utf-8")) == expected | {
        "detail_artifact": "feature/drc_violations.json.gz"
    }


def test_save_drc_feature_preserves_violation_map_if_summary_write_fails(tmp_path, monkeypatch):
    data_dir = tmp_path / "drc_ecc" / "data" / "drc"
    feature_path = tmp_path / "drc_ecc" / "feature" / "drc.step.json"
    data_dir.mkdir(parents=True)
    feature_path.parent.mkdir(parents=True)
    raw = data_dir / "violation_map.json"
    raw.write_text(
        json.dumps([{"type": "Short", "shape": [1, 2, 3, 4, "MET1"]}]),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.DRC.value,
        data=EccData(steps={StepEnum.DRC.value: data_dir}),
        feature=EccFeature(step=feature_path),
    )
    monkeypatch.setattr("chipcompiler.tools.ecc.drc_artifacts.json_write", lambda *_a, **_k: False)

    assert save_drc_feature(step) is False
    assert raw.is_file()
