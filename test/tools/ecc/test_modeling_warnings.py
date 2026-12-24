"""Verify native corner warnings survive step feature publication and checklist construction."""

import json

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import build_metrics_power, build_metrics_sta
from chipcompiler.tools.ecc.signoff.artifacts import _step_artifact_items


def test_sta_modeling_warnings_across_corners(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    step = build_step(workspace, "sta", None, None)
    build_step_space(step)
    assert step.log.dir and step.feature.step
    for i in range(2):
        (step.log.dir / f"sta-corner-{i}.log").write_text(
            "Incomplete SPEF connectivity on pad_net: disconnected RC nodes\n"
            "RC receiver crossing failed: U0:Q -> PAD:IN min rise; "
            "nonbounding RC fallback: zero delay and source slew; timing path retained\n"
        )
    assert build_metrics_sta(workspace, step) is not None
    assert json.loads(step.feature.step.read_text())["sta"]["modeling_warnings"] == {
        "incomplete_spef_net_count": 1,
        "zero_delay_fallback_count": 2,
    }
    items = _step_artifact_items(workspace, step)
    assert {i["id"] for i in items if i["state"] == "warning"} == {
        "quality.sta.incomplete_spef",
        "quality.sta.zero_delay_fallback",
    }


def test_power_macro_model_warnings(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    step = build_step(workspace, "power_analysis", None, None)
    build_step_space(step)
    assert step.log.file and step.feature.step
    lines = [
        "Vector simulation unavailable: sequential cell has no state function "
        "(instance=u0 cell=DTCM)",
        "Macro u1 missing power model",
    ]
    step.log.file.write_text("\n".join(lines))
    step.feature.step.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step": "power_analysis",
                "power_summary": {
                    "schema_version": 1,
                    "internal_uw": 3,
                    "switching_uw": 2,
                    "dynamic_uw": 5,
                    "leakage_uw": 1,
                },
            }
        )
    )
    assert build_metrics_power(workspace, step) is not None
    assert json.loads(step.feature.step.read_text())["modeling_warnings"] == {
        "count": 2,
        "examples": lines,
    }
    items = {i["id"]: i for i in _step_artifact_items(workspace, step)}
    item = items["quality.power_analysis.power_model"]
    assert item["state"] == "warning" and "DTCM" in item["summary"]
