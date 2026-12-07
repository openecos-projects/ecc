"""Decisions a tool made on its own, recognized in a step log."""

from chipcompiler.data.step.notices import Notice, log_notices, run_notices, step_notices

IGNORED = "[WARNING] target_density {} is smaller than utilization {}, ignored\n"


def _notice(target, utilization, level="warning"):
    return {
        "code": "place.target_density_ignored",
        "level": level,
        "values": {"target": target, "utilization": utilization},
        "message": f"density {target} at {utilization}",
    }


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
            "place.target_density",
            0.4,
            {"target": 0.4, "utilization": 0.511},
        )
    ]


def test_a_log_without_such_decisions_has_no_notices():
    assert step_notices(["[WARNING] gpugr backend=auto resolved to cpu_pr_mt"]) == []


def test_log_notices_reads_a_step_log(tmp_path):
    log = tmp_path / "placement.log"
    log.write_text(IGNORED.format(0.4, 0.5))

    assert log_notices(log) == [
        {
            "code": "place.target_density_ignored",
            "message": "place.target_density 0.4 is below the design utilization 0.500, so "
            "DreamPlace placed at 0.500 instead; set place.target_density to at least 0.500 "
            "to choose the density.",
            "level": "warning",
            "param": "place.target_density",
            "values": {"target": 0.4, "utilization": 0.5},
        }
    ]
    assert log_notices(tmp_path / "missing.log") == log_notices(None) == []


def test_an_ignored_default_is_information_and_asks_for_nothing(tmp_path):
    log = tmp_path / "placement.log"
    log.write_text(IGNORED.format(0.4, 0.557))
    asked = []

    def is_default(param, value):
        asked.append((param, value))
        return True

    (notice,) = log_notices(log, is_default=is_default)

    assert asked == [("place.target_density", 0.4)]
    assert (notice.get("level"), notice["message"]) == (
        "info",
        "place.target_density 0.4 (the default) is below the design utilization 0.557, so "
        "DreamPlace placed at 0.557 instead.",
    )
    (chosen,) = log_notices(log, is_default=lambda _param, _value: False)
    assert chosen.get("level") == "warning"


def test_a_run_reports_one_notice_for_the_steps_that_say_the_same():
    steps = [
        ("placement", _notice(0.3, 0.557)),
        ("legalization", _notice(0.3, 0.557)),
    ]

    assert run_notices(steps) == [
        {
            "code": "place.target_density_ignored",
            "steps": ["placement", "legalization"],
            "message": "density 0.3 at 0.557",
        }
    ]


def test_a_run_does_not_report_ignored_defaults_or_merge_different_messages():
    steps = [
        ("placement", _notice(0.3, 0.557)),
        ("diff_sizing", _notice(0.4, 0.459, level="info")),
        ("legalization", _notice(0.35, 0.571)),
    ]

    assert [(notice["steps"], notice["message"]) for notice in run_notices(steps)] == [
        (["placement"], "density 0.3 at 0.557"),
        (["legalization"], "density 0.35 at 0.571"),
    ]


def test_a_run_reports_notices_of_older_ledgers_and_unknown_codes():
    # A ledger written before notices had a level or values: a warning, as it was.
    old = {"code": "place.target_density_ignored", "message": "placed at 0.511"}
    other = {"code": "route.layer_ignored", "message": "M7 is not a routing layer"}

    assert run_notices([("placement", old), ("legalization", old), ("routing", other)]) == [
        {
            "code": "place.target_density_ignored",
            "steps": ["placement", "legalization"],
            "message": "placed at 0.511",
        },
        {
            "code": "route.layer_ignored",
            "steps": ["routing"],
            "message": "M7 is not a routing layer",
        },
    ]
