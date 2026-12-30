"""`ecc flow status`: the project's step selection, as records and as a checklist."""

import json
import os

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.core.completion import complete_flow_step
from chipcompiler.data import DEFAULT_SKIP_STEPS


def _plan(capsys, project_dir, *args):
    rc = cli_main.run(["flow", "status", "--project", project_dir, "--json", *args])
    return rc, json.loads(capsys.readouterr().out)


def _records(records, kind):
    return [record for record in records if record["record"] == kind]


def test_default_selection_lists_every_step_of_the_preset(capsys, create_cli_project):
    rc, records = _plan(capsys, create_cli_project())

    assert rc == 0
    assert records[0] == {
        "record": "flow_status",
        "flow": "rtl2gds",
        "status": "ok",
        "enabled_count": 17,
        "step_count": 17,
        "skip_steps": list(DEFAULT_SKIP_STEPS),
        "insert_steps": [],
        "max_parallel_steps": 4,
    }
    steps = _records(records, "flow_step")
    assert [step["step"] for step in steps if not step["enabled"]] == list(DEFAULT_SKIP_STEPS)
    assert next(step for step in steps if step["step"] == "routing") == {
        "record": "flow_step",
        "position": 7,
        "step": "routing",
        "tool": "placeopt",
        "enabled": True,
        "optional": False,
        "target": False,
        "requires": ["legal"],
        "uses": ["clock_tree"],
        "provides": ["routed"],
        "stage": 7,
        "slot": "",
        "label": "7",
        "parallel_with": [],
        "after": ["cts"],
        "needs": {"clock_tree": "cts", "legal": "cts"},
        "check": False,
        "inserted": False,
    }
    assert [step["step"] for step in steps if step["target"]] == ["harden"]
    assert _records(records, "flow_violation") == []


def test_a_disabled_step_has_a_null_stage_and_the_later_stages_renumber(capsys, create_cli_project):
    rc, records = _plan(capsys, create_cli_project(), "--disable", "drc")

    assert rc == 0
    steps = {step["step"]: step for step in _records(records, "flow_step")}
    assert steps["drc"] == {
        "record": "flow_step",
        "position": 10,
        "step": "drc",
        "tool": "ecc",
        "enabled": False,
        "optional": False,
        "target": False,
        "requires": ["filled"],
        "uses": [],
        "provides": [],
        "stage": None,
        "slot": "",
        "label": "",
        "parallel_with": [],
        "after": ["filler"],
        "needs": {"filled": "filler"},
        "check": True,
        "inserted": False,
    }
    assert steps["lvs"]["parallel_with"] == ["antenna_check", "post_route_lec", "rcx"]
    assert steps["harden"]["stage"] == 12


def _declare_max_parallel_steps(project_dir, value):
    # [flow] is the last table of the project fixture.
    with open(os.path.join(project_dir, "ecc.toml"), "a") as f:
        f.write(f"max_parallel_steps = {value}\n")


def test_the_summary_reports_the_projects_max_parallel_steps(capsys, create_cli_project):
    project_dir = create_cli_project()
    _declare_max_parallel_steps(project_dir, 2)

    rc, records = _plan(capsys, project_dir)

    assert rc == 0
    assert records[0] == {
        "record": "flow_status",
        "flow": "rtl2gds",
        "status": "ok",
        "enabled_count": 17,
        "step_count": 17,
        "skip_steps": list(DEFAULT_SKIP_STEPS),
        "insert_steps": [],
        "max_parallel_steps": 2,
    }


@pytest.mark.parametrize(
    ("value", "legend"),
    [
        (None, "+...+ same number = can run in parallel, up to 4 at once"),
        (3, "+...+ same number = can run in parallel, up to 3 at once"),
        (1, "+...+ same number = independent steps; run one at a time (max_parallel_steps = 1)"),
    ],
)
def test_the_table_legend_states_the_projects_value(capsys, create_cli_project, value, legend):
    project_dir = create_cli_project()
    if value is not None:
        _declare_max_parallel_steps(project_dir, value)

    rc = cli_main.run(["flow", "status", "--project", project_dir])

    assert rc == 0
    assert legend in capsys.readouterr().out.splitlines()


def test_overrides_are_checked_without_writing_the_project(capsys, create_cli_project):
    project_dir = create_cli_project()
    toml_path = os.path.join(project_dir, "ecc.toml")
    with open(toml_path) as f:
        before = f.read()

    rc, records = _plan(capsys, project_dir, "--disable", "placement")

    assert rc == 1
    assert records[0]["status"] == "error"
    assert _records(records, "flow_violation") == [
        {
            "record": "flow_violation",
            "severity": "error",
            "step": "cts",
            "missing": ["placed"],
            "fixes": ["placement"],
            "reason": "cts requires placed; enable placement",
        }
    ]
    with open(toml_path) as f:
        assert f.read() == before


def test_unchecked_synthesis_needs_a_declared_netlist(capsys, create_cli_project):
    rc, records = _plan(capsys, create_cli_project(), "--disable", "synthesis")

    assert rc == 1
    assert records[0]["skip_steps"] == ["synthesis", *DEFAULT_SKIP_STEPS]
    assert _records(records, "flow_input") == [
        {
            "record": "flow_input",
            "severity": "error",
            "step": "pre_floorplan",
            "reason": "step_input_missing: pre_floorplan requires design.netlist",
        }
    ]


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--disable", "harden"], "'harden' ends the flow and cannot be skipped"),
        (["--enable", "cts", "--disable", "cts"], "steps both enabled and disabled: cts"),
        (["--enable", "lec"], "lec is not a flow step to enable or disable"),
        (
            ["--disable", "legalization"],
            "skip_steps names retired flow steps: retired flow step 'legalization' was folded "
            "into 'cts' in the 17-step PlaceOpt flow",
        ),
        (["--disable", "Spin"], "skip_steps names unknown flow steps: Spin"),
    ],
)
def test_invalid_overrides_are_rejected(capsys, create_cli_project, args, reason):
    rc, records = _plan(capsys, create_cli_project(), *args)

    assert rc == 1
    assert records[0]["error"] == "flow_selection_invalid"
    assert records[0]["reason"].startswith(reason)


def test_text_mode_prints_the_checklist_and_its_warnings(capsys, create_cli_project):
    rc = cli_main.run(["flow", "status", "--project", create_cli_project(), "--disable", "cts"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "rtl2gds - 16 of 17 steps enabled" in out
    assert "! warning: routing runs with degraded results without clock_tree; enable cts" in out


@pytest.mark.parametrize(
    ("incomplete", "expected"),
    [
        ("pl", ["placement"]),
        ("PO", ["post_floorplan", "post_route_lec", "power_analysis"]),
        ("zz", []),
    ],
)
def test_step_options_complete_canonical_step_names(incomplete, expected):
    assert complete_flow_step(incomplete) == expected


def test_plain_records_name_the_missing_design_data(capsys, create_cli_project):
    rc = cli_main.run(
        ["flow", "status", "--project", create_cli_project(), "--plain", "--disable", "cts"]
    )

    assert rc == 0
    assert [
        line for line in capsys.readouterr().out.splitlines() if "record=flow_violation" in line
    ] == [
        f'record=flow_violation severity=warning step={step} missing="[\\"clock_tree\\"]" '
        f'fixes="[\\"cts\\"]" reason="{step} runs with degraded results without clock_tree; '
        'enable cts"'
        for step in ("routing", "sta", "power_analysis", "harden")
    ]


def test_a_start_only_range_ends_at_the_canonical_target_name():
    from types import SimpleNamespace

    from chipcompiler.cli.command_handlers.flow_selection import _flow_label

    cfg = SimpleNamespace(flow_preset="rtl2gds")

    assert _flow_label(cfg, {"start_step": "filler"}) == "filler..harden"  # pyright: ignore[reportArgumentType]


def test_flow_status_reports_toml_error_location(tmp_path, capsys):
    (tmp_path / "ecc.toml").write_text("[design]\nname = @\n")
    rc, records = _plan(capsys, str(tmp_path))

    assert (rc, records[0]["error"]) == (1, "config_error")
    assert records[0]["reason"] == "invalid ecc.toml: Invalid value (at line 2, column 8)"
