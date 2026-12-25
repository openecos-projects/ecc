import json

import pytest

from chipcompiler.data import StepEnum, StepMetrics, Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import build_qor_metrics_payload
from chipcompiler.tools.ecc.sta_qor import target_frequency_record, target_period_ns


@pytest.mark.parametrize("value", [True, False, None, 0, -100, "nan", ""])
def test_target_frequency_rejects_invalid_values(value):
    feature = {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": value}}}
    assert target_frequency_record(feature, "feature/sta.step.json") is None


@pytest.mark.parametrize(
    "feature",
    [
        None,
        {},
        {"constraints": {"sdc": {"availability": "unreadable", "target_frequency_mhz": 200}}},
    ],
)
def test_target_frequency_requires_available_evidence(feature):
    assert target_frequency_record(feature, "feature/sta.step.json") is None


def test_target_frequency_is_report_only_and_keeps_its_source():
    feature = {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 200}}}
    assert target_frequency_record(feature, "feature/sta.step.json") == {
        "id": "sta_target_frequency_mhz",
        "display_name": "STA Target Frequency",
        "value": 200.0,
        "unit": "MHz",
        "category": "timing",
        "direction": "trend_only",
        "scope": "all_configured_corners",
        "corner": None,
        "project_role": "final",
        "step_role": "primary",
        "analysis_group": "sta_frequency_margin",
        "rating": {"gate": False, "score": False, "trend": True},
        "confidence": "high",
        "source": {
            "kind": "feature",
            "path": "feature/sta.step.json",
            "selector": "/constraints/sdc/target_frequency_mhz",
        },
    }


def test_target_period_follows_the_same_sdc_evidence():
    feature = {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 200}}}
    assert target_period_ns(feature) == pytest.approx(5.0)
    for unavailable in (
        None,
        {},
        {"constraints": {"sdc": {"availability": "unreadable", "target_frequency_mhz": 200}}},
        {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 0}}},
        {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": "nan"}}},
    ):
        assert target_period_ns(unavailable) is None


def test_target_frequency_is_not_emitted_for_other_steps(tmp_path):
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 200}}}
        )
    )

    payload = build_qor_metrics_payload(workspace, step, StepMetrics())

    assert not any(record["id"] == "sta_target_frequency_mhz" for record in payload["metrics"])
