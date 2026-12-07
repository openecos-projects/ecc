"""What a finished step recorded in its directory."""

import json

from chipcompiler.engine.step.outcome import changed_parameters, step_metrics


def test_step_metrics_reads_the_analysis_metrics(tmp_path):
    (tmp_path / "analysis").mkdir()
    (tmp_path / "analysis" / "qor_metrics.json").write_text(
        json.dumps(
            {
                "metrics": [
                    {"id": "route_wirelength", "value": 5487.6, "unit": "um", "source": "x"},
                    {"value": 1},
                ]
            }
        ),
        encoding="utf-8",
    )

    assert step_metrics(tmp_path / "analysis" / "qor_metrics.json") == [
        {"id": "route_wirelength", "value": 5487.6, "unit": "um"}
    ]


def test_changed_parameters_leaves_out_the_defaults(tmp_path):
    density = {"param": "place.target_density", "value": 0.4, "default": 0.6, "source": "project"}
    (tmp_path / "params.json").write_text(
        json.dumps(
            {
                "parameters": [
                    {
                        "param": "flow.run_analysis",
                        "value": True,
                        "default": True,
                        "source": "default",
                    },
                    density,
                ]
            }
        ),
        encoding="utf-8",
    )

    assert changed_parameters(tmp_path) == [density]


def test_a_step_without_the_files_reports_nothing(tmp_path):
    assert (step_metrics(tmp_path / "missing.json"), step_metrics(None)) == ([], [])
    assert changed_parameters(tmp_path) == []
