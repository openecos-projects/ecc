from pathlib import Path

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.step.cleanup import discard_step_analysis_and_checklist
from chipcompiler.tools.ecc import builder as ecc
from chipcompiler.tools.kepler_formal import builder as kepler_formal
from chipcompiler.tools.yosys import builder as yosys


@pytest.mark.parametrize(
    ("builder", "name"), [(ecc, "sta"), (yosys, "synthesis"), (kepler_formal, "lec@synthesis")]
)
def test_cleanup_removes_only_declared_analysis_and_checklist(tmp_path, builder, name):
    step = builder.build_step(Workspace(directory=tmp_path), name, None, None)
    builder.build_step_space(step)
    analysis = step.analysis.dir
    owned = {p for p in vars(step.analysis).values() if isinstance(p, Path) and p != analysis}
    for path in owned | {step.checklist.path}:
        path.touch()
    (analysis / "notes.txt").write_text("review")
    (analysis / "review").mkdir()
    (analysis / "review/metrics.json").touch()

    discard_step_analysis_and_checklist(step)

    assert not step.checklist.path.exists()
    assert {p.relative_to(analysis).as_posix() for p in analysis.rglob("*")} == {
        "notes.txt",
        "review",
        "review/metrics.json",
    }


def test_cleanup_uses_default_checklist_when_undeclared(tmp_path):
    step = ecc.build_step(Workspace(directory=tmp_path), "placement", None, None)
    ecc.build_step_space(step)
    checklist = step.checklist.path
    assert checklist is not None
    checklist.touch()
    step.checklist.path = None

    discard_step_analysis_and_checklist(step)

    assert not checklist.exists()


@pytest.mark.parametrize("linked", [".", "analysis", "analysis/qor_metrics.json", "checklist.json"])
def test_cleanup_skips_linked_directories_and_files(tmp_path, linked):
    step = ecc.build_step(Workspace(directory=tmp_path), "sta", None, None)
    ecc.build_step_space(step)
    root = step.directory
    assert root is not None
    metrics = root / "analysis/qor_metrics.json"
    checklist = root / "checklist.json"
    metrics.touch()
    checklist.touch()
    link = root / linked
    outside = link.rename(tmp_path / "outside")
    link.symlink_to(outside)

    discard_step_analysis_and_checklist(step)

    assert link.is_symlink()
    assert metrics.is_file() == (linked != "checklist.json")
    assert checklist.is_file() == (linked in {".", "checklist.json"})


@pytest.mark.parametrize("redirect_directory", [True, False])
def test_cleanup_skips_paths_outside_their_directories(tmp_path, redirect_directory):
    step = ecc.build_step(Workspace(directory=tmp_path), "sta", None, None)
    ecc.build_step_space(step)
    outside = tmp_path / "outside"
    outside.mkdir()
    if redirect_directory:
        step.analysis.dir = outside
    metrics = outside / "metrics.json"
    checklist = outside / "checklist.json"
    metrics.touch()
    checklist.touch()
    step.analysis.metrics = metrics
    step.checklist.path = checklist

    discard_step_analysis_and_checklist(step)

    assert {path.name for path in outside.iterdir()} == {"metrics.json", "checklist.json"}
