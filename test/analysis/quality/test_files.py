"""Privileged reads must stay in the chosen workspace, even on corrupt evidence."""

import gzip
import os
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.files import ArtifactTree
from chipcompiler.analysis.quality.project import Project


@pytest.mark.parametrize(
    "name", ["../hidden", "/tmp/path", "linked", "alias/hidden", "pipe", "subdir", "."]
)
def test_readers_decline_untrusted_files(tmp_path, name):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "subdir").mkdir()
    secret = tmp_path / "hidden"
    secret.write_text('{"source":"must not escape"}')
    (root / "alias").symlink_to(tmp_path, target_is_directory=True)
    (root / "linked").symlink_to(secret)
    os.mkfifo(root / "pipe")
    reader = ArtifactTree(root)
    assert reader.read_bytes(name) is None
    assert reader.read_json(name) is None
    assert reader.digest(name) is None
    assert reader.entries(".") is None
    assert reader.read_bytes(secret) is None


def test_gzip_file_is_bounded_after_expansion_and_corruption(tmp_path):
    reader = ArtifactTree(tmp_path)
    path = tmp_path / "valid.json.gz"
    body = b" " * 4096 + b'["example"]'
    path.write_bytes(gzip.compress(body))
    assert reader.read_json(path.name, limit=1024) is None
    assert reader.read_json(path.name, limit=len(body)) == ["example"]
    assert reader.read_json(path.name, limit=len(body) - 1) is None
    path.write_bytes(path.read_bytes()[:-4])
    assert reader.read_json(path.name) is None
    assert not reader.unchanged()


@pytest.mark.parametrize("file", ["later.json", "step/analysis/later.json"])
def test_missing_file_appearing_during_a_query_marks_the_read_stale(tmp_path, file):
    reader = ArtifactTree(tmp_path)
    assert reader.read_json(file) is None
    assert reader.unchanged()
    path = tmp_path / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]")
    assert not reader.unchanged()


def test_input_directory_appearing_during_a_query_marks_the_read_stale(tmp_path):
    reader = ArtifactTree(tmp_path)
    assert reader.entries("origin/rtl") is None
    assert reader.unchanged()
    (tmp_path / "origin/rtl").mkdir(parents=True)
    assert not reader.unchanged()


def test_input_set_is_complete_or_rejected(tmp_path):
    root = tmp_path / "origin"
    root.mkdir()
    (root / "rtl").mkdir()
    (root / "design.sdc").write_bytes(b"clock")
    reader = ArtifactTree(tmp_path)
    assert reader.entries("origin", limit=1) is None
    assert reader.entries("origin", limit=2) == [
        (Path("origin/design.sdc"), 5),
        (Path("origin/rtl"), None),
    ]
    assert reader.unchanged()
    (root / "more.v").write_bytes(b"module")
    assert not reader.unchanged()


def test_evidence_older_than_the_attempt_is_unavailable(chip_project):
    root, add = chip_project
    ws = add()
    path = ws / "result-synthesis/analysis/qor_metrics.json"
    os.utime(path, (1, 1))
    reader = Project(root).workspace("base")
    assert reader.read_json(path.relative_to(ws)) is None
    assert reader.issues[0]["code"] == "stale_artifact"


@pytest.mark.parametrize(
    "file",
    [
        "req.json",
        "state.json",
        ".generations/head.json",
        ".generations/base-synthesis/artifact-manifest.v1.json",
    ],
)
def test_mixed_attempt_evidence_is_excluded(chip_project, file):
    root, add = chip_project
    ws = add()
    (ws / "result-synthesis" / file).write_text('{"attempt_id":"changed"}')
    work = Project(root).workspace("base")
    assert not work.generation_ok(work.steps[0])
    assert work.issues[0]["code"] == "generation_mismatch"


def test_equal_size_ledger_overwrite_is_detected_even_with_the_same_stat(monkeypatch, tmp_path):
    path = tmp_path / "project.json"
    path.write_text('{"workspaceRevision":11}')
    tree = ArtifactTree(tmp_path)
    assert tree.read_json(path.name) == {"workspaceRevision": 11}
    stamp = path.stat()
    path.write_text('{"workspaceRevision":12}')
    monkeypatch.setattr(
        "chipcompiler.analysis.quality.files._stamp",
        lambda _: (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns),
    )
    assert not tree.unchanged()


def test_out_of_range_json_exponents_do_not_break_optional_index(tmp_path):
    (tmp_path / "nonfinite.json").write_text("[1e999,-1e999,Infinity,NaN,1.25]")
    assert ArtifactTree(tmp_path).read_json("nonfinite.json") == [None, None, None, None, 1.25]
