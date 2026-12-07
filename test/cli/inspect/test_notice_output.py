"""How `ecc run` and `ecc status` show the decisions a step's tool made on its own."""

from types import SimpleNamespace

from chipcompiler.cli.inspection.notices import run_notice_records, status_notice_fields


def _notice(target, utilization, level="warning"):
    return {
        "code": "place.target_density_ignored",
        "message": f"density {target} at {utilization}",
        "level": level,
        "param": "place.target_density",
        "values": {"target": target, "utilization": utilization},
    }


def _flow(steps):
    ledger = [{"name": name, "notices": notices} for name, notices in steps]
    return SimpleNamespace(workspace=SimpleNamespace(flow=SimpleNamespace(data={"steps": ledger})))


def test_a_run_reports_a_decision_several_steps_made_once():
    flow = _flow(
        [
            ("placement", [_notice(0.3, 0.557)]),
            ("legalization", [_notice(0.3, 0.557)]),
            ("routing", [_notice(0.3, 0.9)]),
        ]
    )

    assert run_notice_records(flow, ("placement", "legalization", None)) == [
        {
            "kind": "warning",
            "warning": "place.target_density_ignored",
            "steps": ["placement", "legalization"],
            "reason": "density 0.3 at 0.557",
        }
    ]


def test_a_run_does_not_warn_about_an_ignored_default():
    flow = _flow([("placement", [_notice(0.4, 0.557, level="info")])])

    assert run_notice_records(flow, ("placement",)) == []
    assert run_notice_records(flow, ()) == []


def test_status_lists_warnings_and_keeps_every_notice_in_the_json_details():
    chosen, default = _notice(0.3, 0.557), _notice(0.4, 0.557, level="info")

    assert status_notice_fields({"notices": [chosen, default]}, json_output=False) == {
        "notices": ["place.target_density_ignored"]
    }
    assert status_notice_fields({"notices": [default]}, json_output=False) == {}
    assert status_notice_fields({"notices": [default]}, json_output=True) == {
        "notice_details": [default]
    }
    assert status_notice_fields({}, json_output=True) == {}
