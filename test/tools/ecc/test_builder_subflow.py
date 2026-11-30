#!/usr/bin/env python

import csv
import json
from pathlib import Path

import pytest

from chipcompiler.data import OriginDesign, SkippableStepEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import plot as ecc_plot
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.subflow import EccSubFlow


def test_ecc_plot_drc_statis_accepts_path_statis_csv(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.DRC.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.db is not None
    assert step.feature.step is not None
    step.feature.db.write_text(
        json.dumps(
            {
                "Layers": {
                    "cut_layers": [],
                    "routing_layers": [
                        {"layer_name": "M1", "layer_order": 1},
                        {"layer_name": "M2", "layer_order": 2},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    step.feature.step.write_text(
        json.dumps(
            {
                "drc": {
                    "number": 999,
                    "distribution": {
                        "short": {
                            "layers": {
                                "M1": {"number": 2},
                                "M2": {"number": 3},
                            }
                        },
                        "spacing": {
                            "layers": {
                                "M1": {"number": 5},
                                "M2": {"number": 7},
                            }
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    assert ecc_plot.ECCToolsPlot(workspace, step).plot_drc_statis() is True

    assert step.analysis.statis_csv is not None
    with open(step.analysis.statis_csv, newline="") as csvfile:
        assert list(csv.DictReader(csvfile)) == [
            {"Type": "short", "M1": "2", "M2": "3", "total": "5"},
            {"Type": "spacing", "M1": "5", "M2": "7", "total": "12"},
            {"Type": "total", "M1": "7", "M2": "10", "total": "17"},
        ]


def test_ecc_builder_constructs_path_objects_without_changing_text(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    input_def = tmp_path / "input.def"
    input_verilog = tmp_path / "input.v"

    step = build_step(
        workspace=workspace,
        step_name=StepEnum.PLACEMENT.value,
        input_def=input_def,
        input_verilog=input_verilog,
    )

    expected_step_dir = tmp_path / f"{StepEnum.PLACEMENT.value}_ecc"
    expected_output_dir = expected_step_dir / "output"
    assert step.directory == expected_step_dir
    assert isinstance(step.directory, Path)
    assert step.input.def_ == input_def
    assert step.input.verilog == input_verilog
    assert step.output.dir == expected_output_dir
    assert step.analysis.qor_metrics == expected_step_dir / "analysis" / "qor_metrics.json"
    assert step.analysis.qor_summary == expected_step_dir / "analysis" / "qor_summary.json"
    assert step.analysis.qor_hotspots == expected_step_dir / "analysis" / "qor_hotspots.json"
    assert step.analysis.sta_timing_issues == (
        expected_step_dir / "analysis" / "sta_timing_issues.json"
    )
    assert step.report.sta == {"dir": expected_step_dir / "report"}
    assert step.feature.sta == {
        "dir": expected_step_dir / "feature",
        "qor_summary_root": expected_step_dir / "feature",
        "timing_paths_root": expected_step_dir / "feature",
    }


def test_ecc_build_step_space_creates_path_directories(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )

    step = build_step(
        workspace=workspace,
        step_name=StepEnum.FLOORPLAN.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )

    build_step_space(step)

    assert isinstance(step.output.dir, Path)
    assert step.output.dir and step.output.dir.is_dir()
    assert step.data.dir and step.data.dir.is_dir()
    assert step.feature.dir and step.feature.dir.is_dir()
    assert step.report.dir and step.report.dir.is_dir()
    assert step.log.dir and step.log.dir.is_dir()
    assert step.script.dir and step.script.dir.is_dir()
    assert step.analysis.dir and step.analysis.dir.is_dir()
    assert step.directory is not None
    assert (step.directory / "data" / "pl" / "density").is_dir()
    assert (step.directory / "data" / "pl" / "report").is_dir()


def test_ecc_subflow_writes_path_payload_as_json_strings(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.PLACEMENT.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)

    EccSubFlow(workspace, step)

    with open(str(step.subflow.path), encoding="utf-8") as file:
        data = json.load(file)
    assert data["path"] == str(step.subflow.path)


@pytest.mark.parametrize(
    ("step_name", "expected"),
    [
        (
            StepEnum.PRE_FLOORPLAN.value,
            ["load data", "set clock net", "init floorplan", "save data"],
        ),
        (
            StepEnum.MACRO_PLACEMENT.value,
            ["load data", "macro placement", "save data"],
        ),
        (
            StepEnum.POST_FLOORPLAN.value,
            [
                "load data",
                "create tracks",
                "place io pins",
                "tap cell",
                "PDN",
                "save data",
                "analysis",
            ],
        ),
    ],
)
def test_split_floorplan_subflows_are_independent(tmp_path, step_name, expected):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)

    EccSubFlow(workspace, step)

    assert [item["name"] for item in step.subflow.steps] == expected


def test_ecc_builder_uses_explicit_step_directory(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step_directory = tmp_path / "timing_optimization_sizer"

    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
        tool="sizer",
        step_directory=step_directory,
    )

    assert step.name == SkippableStepEnum.TIMING_OPT.value
    assert step.directory == step_directory
    assert isinstance(step.directory, Path)
    assert step.output.dir == step_directory / "output"
    assert step.data.steps[SkippableStepEnum.TIMING_OPT.value] == step_directory / "data" / "to"
    assert step.log.file == step_directory / "log" / f"{SkippableStepEnum.TIMING_OPT.value}.log"
    assert str(step.output.dir) == f"{step_directory}/output"
    assert str(step.data.steps[SkippableStepEnum.TIMING_OPT.value]) == f"{step_directory}/data/to"
    assert str(step.log.file) == f"{step_directory}/log/{SkippableStepEnum.TIMING_OPT.value}.log"


def test_ecc_builder_uses_mj_directory_for_filler(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.FILLER.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )

    assert step.data.steps[StepEnum.FILLER.value] == tmp_path / "filler_ecc" / "data" / "mj"
