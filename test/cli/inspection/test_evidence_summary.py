import pytest

from chipcompiler.cli.inspection.evidence_summary import flow_status


@pytest.mark.parametrize(
    ("required_state", "expected"),
    [
        ("Success", "success"),
        ("Unstart", "partial"),
        ("Ongoing", "ongoing"),
        ("Incomplete", "failed"),
    ],
)
def test_flow_status_keeps_advisory_identity(required_state, expected):
    flow = {
        "schema_version": 3,
        "steps": [
            {"name": "antenna_check", "state": "Incomplete"},
            {"name": "emir", "state": "Incomplete"},
            {"name": "harden", "state": required_state},
        ],
    }

    assert flow_status(flow) == expected
    assert flow["steps"][0]["state"] == "Incomplete"


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (
            [{"name": "synthesis", "state": "Failed"}, {"name": "harden", "state": "Bogus"}],
            "failed",
        ),
        (
            [{"name": "synthesis", "state": "Blocked"}, {"name": "harden", "state": "Bogus"}],
            "blocked",
        ),
        (
            [{"name": "synthesis", "state": "Unstart"}, {"name": "harden", "state": "Bogus"}],
            "partial",
        ),
        (
            [{"name": "synthesis", "state": "Success"}, {"name": "harden", "state": "Bogus"}],
            "unknown",
        ),
        ([{"name": "synthesis", "state": "Failed"}, None], "failed"),
        ([{"name": [], "state": "Incomplete"}, {"name": "synthesis", "state": "Failed"}], "failed"),
        ([{"name": "synthesis", "state": "Failed"}, {"name": [], "state": "Incomplete"}], "failed"),
        ([{"name": [], "state": "Unstart"}], "unstart"),
        ([{"name": [], "state": "Success"}], "success"),
        ([{"name": [], "state": "Skipped"}], "success"),
        ([{"name": "synthesis", "state": "Success"}, None], "unknown"),
        ([{"name": "harden", "state": "Bogus"}], "unknown"),
    ],
)
def test_flow_status_precedence_with_unknown_step_states(steps, expected):
    assert flow_status({"schema_version": 3, "steps": steps}) == expected
