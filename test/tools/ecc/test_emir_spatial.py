"""Native EMIR binary display assets are isolated from text reports and cleared on rerun."""

from chipcompiler.tools.ecc.emir_artifacts import discard_ir_snapshot, publish_emir_reports


def test_discard_ir_snapshot_removes_display_and_temp_artifacts_only(tmp_path):
    reporter = tmp_path / "emir_reporter"
    reporter.mkdir()
    for name in ("ir-vdd.gdisplay", "em-current.gdisplay", "partial.tmp", "ir.rpt"):
        (reporter / name).touch()

    discard_ir_snapshot(tmp_path)

    assert list(reporter.iterdir()) == [reporter / "ir.rpt"]


def test_binary_assets_are_excluded_from_report_publication_and_discarded_on_rerun(tmp_path):
    data = tmp_path / "data"
    reporter = data / "emir_reporter"
    reporter.mkdir(parents=True)
    for name in ("ir-samples.gdisplay", "em-current.gdisplay", "partial.tmp", "ir.rpt"):
        (reporter / name).touch()

    reports = tmp_path / "reports"
    publish_emir_reports(data, reports)

    assert sorted(p.name for p in reports.iterdir()) == ["ir.rpt"]
    assert not (reporter / "ir.rpt").exists()

    discard_ir_snapshot(data)
    assert list(reporter.iterdir()) == []
