import json
from pathlib import Path

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.subflow import EccSubFlow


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
    assert list(step.data.dir.iterdir()) == []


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
    step_directory = tmp_path / "custom_routing_placeopt"

    step = build_step(
        workspace=workspace,
        step_name=StepEnum.ROUTING.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
        tool="placeopt",
        step_directory=step_directory,
    )

    assert step.name == StepEnum.ROUTING.value
    assert step.directory == step_directory
    assert isinstance(step.directory, Path)
    assert step.output.dir == step_directory / "output"
    assert step.data.steps[StepEnum.ROUTING.value] == step_directory / "data" / "rt"
    assert step.log.file == step_directory / "log" / f"{StepEnum.ROUTING.value}.log"
    assert str(step.output.dir) == f"{step_directory}/output"
    assert str(step.data.steps[StepEnum.ROUTING.value]) == f"{step_directory}/data/rt"
    assert str(step.log.file) == f"{step_directory}/log/{StepEnum.ROUTING.value}.log"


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
