import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import EccStep, Workspace
from chipcompiler.engine.flow.completion import summarize_step_checklist
from chipcompiler.engine.flow.runner import EngineFlow
from test.flow_fixture import step_directory


def _step(path: Path):
    return SimpleNamespace(name="drc", tool="ecc", checklist=SimpleNamespace(path=path))


def test_summarize_step_checklist_maps_ready_to_passed(tmp_path):
    path = tmp_path / "checklist.json"
    path.write_text(
        json.dumps(
            {
                "status": "ready",
                "summary": {"passed": 2, "blocked": 0},
                "requirements_status": "present",
                "checker_revision": "checklist-v3",
                "generated_at": "2026-10-12T00:00:00Z",
                "checklist": [{"id": "drc.clean", "blocked": False}],
            }
        )
    )

    result: Any = summarize_step_checklist(_step(path), succeeded=True)

    assert result["status"] == "passed"
    assert result["blocked"] is False
    assert result["summary"]["passed"] == 2
    assert result["requirements_status"] == "present"
    assert result["revision"] == "checklist-v3"
    assert result["updated_at"] == "2026-10-12T00:00:00Z"
    assert "items" not in result


def test_summarize_step_checklist_preserves_blocked_items(tmp_path):
    path = tmp_path / "checklist.json"
    path.write_text(
        json.dumps(
            {
                "status": "blocked",
                "requirements_status": "present",
                "checklist": [{"id": "sta.setup", "blocked": True}],
            }
        )
    )

    result: Any = summarize_step_checklist(_step(path), succeeded=False)

    assert result == {
        "status": "blocked",
        "blocked": True,
        "failed_items": ["sta.setup"],
        "requirements_status": "present",
        "source": str(path),
    }


def test_summarize_step_checklist_marks_no_requirements_explicitly(tmp_path):
    path = tmp_path / "checklist.json"
    path.write_text(
        json.dumps(
            {
                "status": "ready",
                "requirements_status": "none",
                "checklist": [],
            }
        )
    )

    result: Any = summarize_step_checklist(_step(path), succeeded=True)

    assert (result["status"], result["requirements_status"], result["failed_items"]) == (
        "passed",
        "none",
        [],
    )


def test_summarize_step_checklist_of_a_step_that_did_not_succeed_is_unknown(tmp_path):
    path = tmp_path / "checklist.json"
    path.write_text(
        json.dumps(
            {
                "status": "ready",
                "requirements_status": "present",
                "checklist": [{"id": "drc.clean", "blocked": False}],
            }
        )
    )

    result: Any = summarize_step_checklist(_step(path), succeeded=False)

    assert (result["status"], result["blocked"]) == ("unknown", False)


def test_summarize_step_checklist_is_unknown_for_legacy_missing_file(tmp_path):
    result: Any = summarize_step_checklist(_step(tmp_path / "missing.json"), succeeded=True)

    assert result["status"] == "unknown"
    assert result["blocked"] is False


def test_sync_step_checklist_persists_projection(tmp_path):
    from chipcompiler.engine.flow.completion import sync_step_checklist

    path = tmp_path / "checklist.json"
    path.write_text(
        json.dumps(
            {
                "status": "blocked",
                "requirements_status": "present",
                "checklist": [{"id": "drc", "blocked": True}],
            }
        )
    )
    step = _step(path)

    class Flow:
        def __init__(self):
            self.step = {"name": "drc", "tool": "ecc"}
            self.saved = False

        def get_step(self, name, tool):
            return self.step

        def save(self):
            self.saved = True
            return True

    flow = Flow()
    result: Any = sync_step_checklist(flow, step)

    assert result["status"] == "blocked"
    step_data: Any = flow.step
    assert "checklist" not in step_data
    assert step_data["checklist_status"]["blocked"] is True
    assert step_data["checklist_status"]["failed_items"] == ["drc"]
    assert flow.saved is True


@pytest.mark.parametrize(
    ("state", "items", "status"),
    [
        ("Success", [{"id": "drc.clean", "blocked": False}], "passed"),
        ("Success", [], "passed"),
        ("Incomplete", [], "unknown"),
        ("Incomplete", [{"id": "drc.clean", "blocked": False}], "unknown"),
    ],
)
def test_sync_step_checklist_passes_only_a_succeeded_step(tmp_path, state, items, status):
    from chipcompiler.engine.flow.completion import sync_step_checklist

    path = tmp_path / "checklist.json"
    path.write_text(json.dumps({"status": "ready", "checklist": items}))
    flow_step: dict[str, Any] = {"name": "drc", "tool": "ecc", "state": state}
    flow = SimpleNamespace(get_step=lambda name, tool: flow_step, save=lambda: True)

    sync_step_checklist(flow, _step(path))

    assert flow_step["checklist_status"]["status"] == status


def test_flow_items_ignore_steps_outside_the_ledger_range():
    from chipcompiler.tools.ecc.signoff_checklist import _flow_items

    steps = [
        {"name": "filler", "tool": "ecc", "state": "Success"},
        {"name": "harden", "tool": "ecc", "state": "Success"},
    ]

    class Flow:
        def steps(self):
            return steps

        def has_step(self, name, tool=None):
            value = name.value if hasattr(name, "value") else name
            return any(step["name"] == value for step in steps)

    workspace = SimpleNamespace(
        flow=Flow(),
        directory=Path("/tmp/bounded-workspace"),
        design=SimpleNamespace(name="gcd"),
    )

    items = _flow_items(cast(Workspace, workspace))

    assert not any(item["step"] == "routing" for item in items)
    assert any(item["step"] == "harden" and item["state"] == "pass" for item in items)


def test_a_blocked_checklist_gates_the_next_step_past_an_inserted_lec(tmp_path):
    workspace: Any = Workspace(directory=tmp_path)
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "cts",
                "tool": "ecc",
                "category": "PNR",
                "checklist_status": {"status": "blocked", "blocked": True},
                **step_directory("cts", "ecc"),
            },
            {
                "name": "lec@cts",
                "tool": "kepler_formal",
                "category": "PNR",
                **step_directory("lec@cts", "kepler_formal"),
            },
            {
                "name": "legalization",
                "tool": "dreamplace",
                "category": "PNR",
                **step_directory("legalization", "dreamplace"),
            },
        ],
    }

    assert [
        flow._blocked_checklist_prerequisite(EccStep(name=name, tool=tool))
        for name, tool in (("lec@cts", "kepler_formal"), ("legalization", "dreamplace"))
    ] == ["cts", "cts"]
