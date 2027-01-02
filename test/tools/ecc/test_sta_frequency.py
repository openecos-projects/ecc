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


def _write_sta_workspace_fixture(
    tmp_path,
    corners_payload: dict[str, dict | None],
):
    from chipcompiler.data import OriginDesign
    from chipcompiler.tools.ecc import metrics as ecc_metrics

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top", top_module="top"))
    step = build_step(workspace, StepEnum.STA.value, input_def=None, input_verilog=None)
    build_step_space(step)
    sta_config = tmp_path / "sta.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    {
                        "corner": "MAX",
                        "temperature": 125,
                        "path": ["/pdk/lib/top_ss_1p08_125.lib"],
                    },
                    {
                        "corner": "MIN",
                        "temperature": -40,
                        "path": ["/pdk/lib/top_ff_1p32_m40.lib"],
                    },
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["RCbest"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = sta_config
    assert step.feature.dir is not None
    for corner, payload in corners_payload.items():
        if payload is None:
            continue
        summary_path = step.feature.dir / corner / "qor_summary.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(payload), encoding="utf-8")

    metrics = ecc_metrics.build_metrics_sta(workspace, step)
    assert metrics is not None
    assert step.feature.step is not None
    assert step.analysis.qor_metrics is not None
    assert step.analysis.qor_summary is not None
    sta_feature = json.loads(step.feature.step.read_text(encoding="utf-8"))["sta"]
    qor_metrics = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    qor_summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    records = {record["id"]: record for record in qor_metrics["metrics"]}
    return metrics, sta_feature, qor_metrics, qor_summary, records


def _corner_payload(
    *,
    setup_wns: float,
    frequency_mhz: float | None | object = ...,
    reg2reg_frequency_mhz: float | None | object = ...,
    group_frequency_mhz: float | None | object = ...,
    group_reg2reg_frequency_mhz: float | None | object = ...,
) -> dict:
    setup: dict = {"wns": setup_wns, "tns": 0.0, "nvp": 0}
    if frequency_mhz is not ...:
        setup["frequency_mhz"] = frequency_mhz
    if reg2reg_frequency_mhz is not ...:
        setup["reg2reg_frequency_mhz"] = reg2reg_frequency_mhz

    group_setup: dict = {"wns": setup_wns, "tns": 0.0, "nvp": 0}
    if group_frequency_mhz is not ...:
        group_setup["frequency_mhz"] = group_frequency_mhz
    if group_reg2reg_frequency_mhz is not ...:
        group_setup["reg2reg_frequency_mhz"] = group_reg2reg_frequency_mhz

    hold = {"wns": 0.1, "tns": 0.0, "nvp": 0}
    return {
        "path_groups": [{"name": "core", "setup": group_setup, "hold": hold}],
        "summary": {"setup": setup, "hold": hold},
        "design_statistics": {"tran": 0, "cap": 0, "fanout": 0},
    }


@pytest.mark.parametrize(
    ("frequency_mhz", "reg2reg_frequency_mhz", "expected_freq", "expected_reg2reg"),
    [
        (185.0, 245.5, 185.0, 245.5),
        (None, 240.0, None, 240.0),
        (210.0, None, 210.0, None),
        (210.0, ..., 210.0, None),
        (None, None, None, None),
    ],
    ids=["both", "reg2reg_only", "comb_only", "legacy_omitted", "both_null"],
)
def test_read_sta_qor_summary_parses_optional_reg2reg_frequency(
    tmp_path, frequency_mhz, reg2reg_frequency_mhz, expected_freq, expected_reg2reg
):
    from chipcompiler.analysis.qor.sta import read_sta_qor_summary

    path = tmp_path / "qor_summary.json"
    payload = _corner_payload(
        setup_wns=1.2,
        frequency_mhz=frequency_mhz,
        reg2reg_frequency_mhz=reg2reg_frequency_mhz,
    )
    path.write_text(json.dumps(payload), encoding="utf-8")

    parsed = read_sta_qor_summary("MAX_125/RCworst", path)
    assert parsed is not None
    assert parsed.frequency_mhz == expected_freq
    assert parsed.reg2reg_frequency_mhz == expected_reg2reg


@pytest.mark.parametrize("require_hold", [True, False])
@pytest.mark.parametrize("bad_value", [0, -1, "200", "bad", True, float("inf"), float("nan")])
def test_read_sta_qor_summary_rejects_invalid_reg2reg_frequency(tmp_path, require_hold, bad_value):
    from chipcompiler.analysis.qor.sta import read_sta_qor_summary

    path = tmp_path / "qor_summary.json"
    payload = _corner_payload(
        setup_wns=1.2,
        frequency_mhz=180.0,
        reg2reg_frequency_mhz=bad_value,
    )
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert read_sta_qor_summary("MAX_125/RCworst", path, require_hold=require_hold) is None


def test_sta_measurements_tracks_both_overall_and_reg2reg_frequency(tmp_path):
    metrics, sta_feature, qor_metrics, qor_summary, records = _write_sta_workspace_fixture(
        tmp_path,
        {
            "MAX_125/RCworst": _corner_payload(
                setup_wns=0.5,
                frequency_mhz=185.0,
                reg2reg_frequency_mhz=260.0,
                group_frequency_mhz=185.0,
                group_reg2reg_frequency_mhz=260.0,
            ),
            "MIN_m40/RCbest": _corner_payload(
                setup_wns=0.8,
                frequency_mhz=220.0,
                reg2reg_frequency_mhz=245.5,
                group_frequency_mhz=220.0,
                group_reg2reg_frequency_mhz=245.5,
            ),
        },
    )

    assert qor_metrics["integrity"]["status"] == "pass"
    assert qor_summary["missing_metrics"] == []
    assert qor_summary["quality_status"] == "pass"

    assert records["sta_frequency_mhz"]["value"] == 185.0
    assert records["sta_frequency_mhz"]["corner"] == "MAX_125/RCworst"
    reg2reg = records["sta_reg2reg_frequency_mhz"]
    assert reg2reg["value"] == 245.5
    assert reg2reg["unit"] == "MHz"
    assert reg2reg["direction"] == "higher_is_better"
    assert reg2reg["corner"] == "MIN_m40/RCbest"
    assert reg2reg["analysis_group"] == "sta_frequency_margin"
    assert reg2reg["rating"] == {"gate": False, "score": False, "trend": True}
    assert reg2reg["source"] == {
        "kind": "feature",
        "path": "feature/MIN_m40/RCbest/qor_summary.json",
        "selector": "/summary/setup/reg2reg_frequency_mhz",
    }

    signoff = sta_feature["signoff_metrics"]
    assert signoff["frequency"] == {
        "status": "pass",
        "minimum_mhz": 185.0,
        "corner": "MAX_125/RCworst",
    }
    assert signoff["reg2reg_frequency"] == {
        "status": "pass",
        "minimum_mhz": 245.5,
        "corner": "MIN_m40/RCbest",
    }

    core_group = metrics.data["sta_path_group_metrics"]["path_groups"][0]
    assert core_group["setup"]["minimum_frequency_mhz"] == 185.0
    assert core_group["setup"]["minimum_frequency_mhz_corner"] == "MAX_125/RCworst"
    assert core_group["setup"]["minimum_reg2reg_frequency_mhz"] == 245.5
    assert core_group["setup"]["minimum_reg2reg_frequency_mhz_corner"] == "MIN_m40/RCbest"


def test_sta_measurements_surfaces_reg2reg_when_overall_frequency_is_null(tmp_path):
    metrics, sta_feature, qor_metrics, qor_summary, records = _write_sta_workspace_fixture(
        tmp_path,
        {
            "MAX_125/RCworst": _corner_payload(
                setup_wns=1.2,
                frequency_mhz=None,
                reg2reg_frequency_mhz=240.0,
                group_frequency_mhz=None,
                group_reg2reg_frequency_mhz=240.0,
            ),
            "MIN_m40/RCbest": _corner_payload(
                setup_wns=2.1,
                frequency_mhz=None,
                reg2reg_frequency_mhz=310.0,
                group_frequency_mhz=None,
                group_reg2reg_frequency_mhz=310.0,
            ),
        },
    )

    assert qor_metrics["integrity"]["status"] == "pass"
    assert qor_summary["missing_metrics"] == []
    assert qor_summary["quality_status"] == "pass"
    assert "sta_frequency_mhz" not in records
    assert records["sta_reg2reg_frequency_mhz"]["value"] == 240.0
    assert records["sta_reg2reg_frequency_mhz"]["corner"] == "MAX_125/RCworst"

    signoff = sta_feature["signoff_metrics"]
    assert signoff["frequency"] == {"status": "unavailable", "minimum_mhz": None, "corner": None}
    assert signoff["reg2reg_frequency"] == {
        "status": "pass",
        "minimum_mhz": 240.0,
        "corner": "MAX_125/RCworst",
    }
    core_setup = metrics.data["sta_path_group_metrics"]["path_groups"][0]["setup"]
    assert "minimum_frequency_mhz" not in core_setup
    assert core_setup["minimum_reg2reg_frequency_mhz"] == 240.0


@pytest.mark.parametrize(
    ("frequency_mhz", "reg2reg_frequency_mhz"),
    [
        (210.0, None),
        (210.0, ...),
        (None, None),
    ],
    ids=["comb_null_reg2reg", "legacy_omitted_reg2reg", "both_null"],
)
def test_sta_measurements_handles_missing_or_null_reg2reg_backward_compatibly(
    tmp_path, frequency_mhz, reg2reg_frequency_mhz
):
    metrics, sta_feature, qor_metrics, qor_summary, records = _write_sta_workspace_fixture(
        tmp_path,
        {
            "MAX_125/RCworst": _corner_payload(
                setup_wns=0.8,
                frequency_mhz=frequency_mhz,
                reg2reg_frequency_mhz=reg2reg_frequency_mhz,
                group_frequency_mhz=frequency_mhz,
                group_reg2reg_frequency_mhz=reg2reg_frequency_mhz,
            ),
            "MIN_m40/RCbest": _corner_payload(
                setup_wns=1.0,
                frequency_mhz=frequency_mhz,
                reg2reg_frequency_mhz=reg2reg_frequency_mhz,
                group_frequency_mhz=frequency_mhz,
                group_reg2reg_frequency_mhz=reg2reg_frequency_mhz,
            ),
        },
    )

    assert qor_metrics["integrity"]["status"] == "pass"
    assert qor_summary["missing_metrics"] == []
    assert qor_summary["quality_status"] == "pass"
    assert "sta_reg2reg_frequency_mhz" not in records
    assert sta_feature["signoff_metrics"]["reg2reg_frequency"] == {
        "status": "unavailable",
        "minimum_mhz": None,
        "corner": None,
    }
    if frequency_mhz is None:
        assert "sta_frequency_mhz" not in records
        assert sta_feature["signoff_metrics"]["frequency"]["status"] == "unavailable"
    else:
        assert records["sta_frequency_mhz"]["value"] == frequency_mhz
        assert sta_feature["signoff_metrics"]["frequency"]["status"] == "pass"
    core_setup = metrics.data["sta_path_group_metrics"]["path_groups"][0]["setup"]
    assert "minimum_reg2reg_frequency_mhz" not in core_setup


def test_sta_measurements_marks_reg2reg_frequency_incomplete_when_corner_missing(tmp_path):
    _, sta_feature, _, _, records = _write_sta_workspace_fixture(
        tmp_path,
        {
            "MAX_125/RCworst": _corner_payload(
                setup_wns=0.5,
                frequency_mhz=None,
                reg2reg_frequency_mhz=240.0,
            ),
            "MIN_m40/RCbest": None,
        },
    )

    assert records["sta_reg2reg_frequency_mhz"]["value"] == 240.0
    assert sta_feature["signoff_metrics"]["reg2reg_frequency"] == {
        "status": "incomplete",
        "minimum_mhz": 240.0,
        "corner": "MAX_125/RCworst",
    }


@pytest.mark.parametrize("bad_value", ["200", "20%", 0, -1, True, float("inf"), float("nan")])
def test_sta_path_group_metrics_ignores_invalid_frequency_values(tmp_path, bad_value):
    metrics, _, _, _, _ = _write_sta_workspace_fixture(
        tmp_path,
        {
            "MAX_125/RCworst": _corner_payload(
                setup_wns=0.5,
                frequency_mhz=185.0,
                reg2reg_frequency_mhz=240.0,
                group_frequency_mhz=bad_value,
                group_reg2reg_frequency_mhz=bad_value,
            ),
            "MIN_m40/RCbest": _corner_payload(
                setup_wns=0.8,
                frequency_mhz=220.0,
                reg2reg_frequency_mhz=310.0,
                group_frequency_mhz=220.0,
                group_reg2reg_frequency_mhz=310.0,
            ),
        },
    )

    path_group_metrics = metrics.data["sta_path_group_metrics"]
    max_record = next(
        record for record in path_group_metrics["records"] if record["corner"] == "MAX_125/RCworst"
    )
    assert "frequency_mhz" not in max_record["setup"]
    assert "reg2reg_frequency_mhz" not in max_record["setup"]
    core_setup = path_group_metrics["path_groups"][0]["setup"]
    assert core_setup["minimum_frequency_mhz"] == 220.0
    assert core_setup["minimum_frequency_mhz_corner"] == "MIN_m40/RCbest"
    assert core_setup["minimum_reg2reg_frequency_mhz"] == 310.0
    assert core_setup["minimum_reg2reg_frequency_mhz_corner"] == "MIN_m40/RCbest"
