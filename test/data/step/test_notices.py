"""Decisions a tool made on its own, recognized in a step log."""

from chipcompiler.data.step.notices import Notice, log_notices, step_notices


def test_dreamplace_ignoring_a_target_density_below_the_utilization():
    lines = [
        "[INFO   ] parameters = {...}",
        "[WARNING] target_density 0.4 is smaller than utilization 0.511338, ignored",
        "[WARNING] target_density 0.4 is smaller than utilization 0.511338, ignored",
        "utilization = 0.511338, target_density = 0.511338",
    ]

    assert step_notices(lines) == [
        Notice(
            "place.target_density_ignored",
            "place.target_density 0.4 is below the design utilization 0.511, so DreamPlace "
            "placed at 0.511 instead; set place.target_density to at least 0.511 to choose "
            "the density.",
        )
    ]


def test_a_log_without_such_decisions_has_no_notices():
    assert step_notices(["[WARNING] gpugr backend=auto resolved to cpu_pr_mt"]) == []


def test_log_notices_reads_a_step_log(tmp_path):
    log = tmp_path / "placement.log"
    log.write_text("[WARNING] target_density 0.4 is smaller than utilization 0.5, ignored\n")

    assert [notice["code"] for notice in log_notices(log)] == ["place.target_density_ignored"]
    assert log_notices(tmp_path / "missing.log") == log_notices(None) == []
