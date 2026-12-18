from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc.eccdb_module import EccDbModule


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"work_dir": ""}, "work_dir"),
        ({"report_dir": ""}, "report_dir"),
        ({"feature_dir": ""}, "feature_dir"),
        ({"max_paths": True}, "max_paths"),
        ({"max_paths": 0}, "max_paths"),
        ({"max_paths_per_analysis": False}, "max_paths_per_analysis"),
        ({"max_paths_per_analysis": -1}, "max_paths_per_analysis"),
    ],
)
def test_timing_validates_artifact_paths_and_limits_before_native_run(tmp_path, overrides, field):
    native = Mock()
    options = {
        "work_dir": tmp_path / "work",
        "report_dir": tmp_path / "reports",
        "feature_dir": tmp_path / "features",
        **overrides,
    }
    with pytest.raises(ValueError, match=field):
        EccDbModule(native).run_timing(**options)
    native.run_sta.assert_not_called()


@pytest.mark.parametrize("modes", [("report",), ("structured",), ("report", "structured")])
def test_timing_publishes_reports_and_structured_data_separately(tmp_path, modes):
    native = Mock()
    reports = tmp_path / "reports"
    features = tmp_path / "features"

    def run_sta(_config, options):
        work_dir = Path(options["temp_directory_path"])
        timing = work_dir / "timing_reporter"
        sdf = work_dir / "sdf_writer"
        timing.mkdir(parents=True)
        sdf.mkdir()
        (timing / "paths.rpt").write_text("report")
        (timing / "qor_summary.json").write_text("{}")
        (sdf / "design.sdf").write_text("sdf")
        assert options["output_timing_reports"] == int("report" in modes)
        assert options["output_timing_features"] == int("structured" in modes)

    native.run_sta.side_effect = run_sta
    EccDbModule(native).run_timing(
        work_dir=tmp_path / "work",
        report_dir=reports if "report" in modes else "",
        feature_dir=features if "structured" in modes else "",
        output_modes=modes,
    )
    assert {p.name for p in reports.glob("*")} == (
        {"paths.rpt", "design.sdf.gz"} if "report" in modes else set()
    )
    assert {p.name for p in features.glob("*")} == (
        {"qor_summary.json"} if "structured" in modes else set()
    )
