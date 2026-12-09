"""`ecc flow status`: the project's step selection, as records and as a checklist."""

import json
import os
from pathlib import Path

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
        "enabled_count": 21,
        "step_count": 22,
        "skip_steps": list(DEFAULT_SKIP_STEPS),
        "insert_steps": [],
        "max_parallel_steps": 4,
    }
    steps = _records(records, "flow_step")
    assert [step["step"] for step in steps if not step["enabled"]] == list(DEFAULT_SKIP_STEPS)
    assert next(step for step in steps if step["step"] == "routing") == {
        "record": "flow_step",
        "position": 12,
        "step": "routing",
        "tool": "ecc",
        "enabled": True,
        "optional": False,
        "target": False,
        "requires": ["legal"],
        "uses": ["clock_tree"],
        "provides": ["routed"],
        "stage": 11,
        "slot": "",
        "label": "11",
        "parallel_with": [],
        "after": ["timing_optimization", "cts"],
        "needs": {"clock_tree": "cts", "legal": "timing_optimization"},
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
        "position": 15,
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
    assert steps["harden"]["stage"] == 16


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
        "enabled_count": 21,
        "step_count": 22,
        "skip_steps": list(DEFAULT_SKIP_STEPS),
        "insert_steps": [],
        "max_parallel_steps": 2,
    }


@pytest.mark.parametrize(
    ("value", "legend"),
    [
        (None, "┐…┘ same number = can run in parallel, up to 4 at once"),
        (3, "┐…┘ same number = can run in parallel, up to 3 at once"),
        (1, "┐…┘ same number = independent steps; run one at a time (max_parallel_steps = 1)"),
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

    rc, records = _plan(
        capsys, project_dir, "--disable", "legalization", "--disable", "timing_optimization"
    )

    assert rc == 1
    assert records[0]["status"] == "error"
    assert _records(records, "flow_violation") == [
        {
            "record": "flow_violation",
            "severity": "error",
            "step": "routing",
            "missing": ["legal"],
            "fixes": ["timing_optimization", "legalization"],
            "reason": "routing requires legal; enable timing_optimization or legalization",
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
    assert "rtl2gds · 20 of 22 steps enabled" in out
    assert "! warning: routing runs with degraded results without clock_tree; enable cts" in out


@pytest.mark.parametrize(
    ("incomplete", "expected"),
    [
        ("ti", ["timing_optimization"]),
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


def test_routability_pnr_preset_validates_entry_inputs_and_manifest_range(
    tmp_path, capsys, create_cli_project, set_flow_preset
):
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.project.manifest_write import manifest_range_for_flow

    project_dir = create_cli_project()
    set_flow_preset(project_dir, "routability_pnr")
    def_file = tmp_path / "floorplan.def"
    netlist_file = tmp_path / "floorplan.v"
    def_file.write_text("DESIGN gcd ;\nEND DESIGN\n", encoding="utf-8")
    netlist_file.write_text("module gcd; endmodule\n", encoding="utf-8")

    # Without DEF + netlist, flow status reports missing entry inputs for preplace.
    rc, missing_records = _plan(capsys, project_dir)
    assert rc == 1
    assert _records(missing_records, "flow_status") == [
        {
            "record": "flow_status",
            "flow": "routability_pnr",
            "status": "error",
            "enabled_count": 5,
            "step_count": 5,
            "skip_steps": [],
            "insert_steps": [],
            "max_parallel_steps": 4,
        }
    ]
    assert _records(missing_records, "flow_input") == [
        {
            "record": "flow_input",
            "severity": "error",
            "step": "preplace",
            "reason": "step_input_missing: preplace requires design.def",
        },
        {
            "record": "flow_input",
            "severity": "error",
            "step": "preplace",
            "reason": "step_input_missing: preplace requires design.netlist",
        },
    ]

    # Once DEF + netlist are declared, flow status succeeds with the 5-step chain.
    toml_path = Path(project_dir) / "ecc.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            "[design]\n",
            f'[design]\ndef = "{def_file}"\nnetlist = "{netlist_file}"\n',
            1,
        ),
        encoding="utf-8",
    )
    rc, ready_records = _plan(capsys, project_dir)
    assert rc == 0
    assert _records(ready_records, "flow_status") == [
        {
            "record": "flow_status",
            "flow": "routability_pnr",
            "status": "ok",
            "enabled_count": 5,
            "step_count": 5,
            "skip_steps": [],
            "insert_steps": [],
            "max_parallel_steps": 4,
        }
    ]
    assert [(step["step"], step["enabled"]) for step in _records(ready_records, "flow_step")] == [
        ("preplace", True),
        ("placement", True),
        ("cts", True),
        ("legalization", True),
        ("routing", True),
    ]
    assert manifest_range_for_flow(load_project_config(str(toml_path)), None) == (
        "preplace",
        "routing",
    )
