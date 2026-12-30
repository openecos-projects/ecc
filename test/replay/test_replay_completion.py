import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.replay.artifacts import reference_geometry
from chipcompiler.replay.capture import capture_native, capture_step, capture_subflow
from chipcompiler.replay.completion import finalize, prepare
from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.metrics import attach_comparisons
from test.data.bundle import bundle_directory
from test.geometry_fixture import write_manifest


def setup(tmp_path):
    workspace = SimpleNamespace(
        directory=tmp_path, parameters=SimpleNamespace(data={"replay": {"enabled": True}})
    )
    step = SimpleNamespace(
        name="synthesis",
        tool="yosys",
        directory=tmp_path / "Synthesis_yosys",
        output=SimpleNamespace(),
        checklist=SimpleNamespace(path=tmp_path / "checklist.json"),
    )
    return workspace, step


def test_parent_freezes_checklist_after_tool_returns_and_never_overwrites_new_attempt(tmp_path):
    workspace, step = setup(tmp_path)
    attempt = prepare(workspace, step)
    with capture_step(workspace, step, attempt_id=attempt) as outcome:
        capture_subflow("run yosys", "Success")
        outcome["ok"] = True
    root = step.directory / "output/geometry/replay"
    assert json.loads((root / "manifest.json").read_text())["status"] == "sealed"
    checklist = {"status": "blocked", "checklist": [{"title": "Check", "blocked": True}]}
    step.checklist.path.write_text(json.dumps(checklist))
    sealed = root / f"attempts/{attempt}/manifest.json"
    content = json.loads(sealed.read_text())
    content["result_metrics"] = [
        {"id": "equivalence", "value": "proven"},
        {"id": "count", "value": 1},
    ]
    sealed.write_text(json.dumps(content))
    step.analysis = SimpleNamespace(qor_metrics=tmp_path / "metrics.json")
    step.analysis.qor_metrics.write_text(json.dumps({"metrics": [{"id": "count", "value": 2}]}))
    finalize(workspace, step, attempt, "Success", checklist_current=True)
    manifest_path = root / f"attempts/{attempt}/manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert manifest["result_metrics"] == [
        {"id": "equivalence", "value": "proven"},
        {"id": "count", "value": 2},
    ]
    assert manifest["result_checklist"] == checklist
    step.checklist.path.write_text('{"status":"ready","checklist":[]}')
    assert json.loads(manifest_path.read_text())["result_checklist"] == checklist
    newer = prepare(workspace, step)
    finalize(workspace, step, attempt, "Imcomplete")
    assert json.loads((root / "manifest.json").read_text())["attempt_id"] == newer


def test_parent_failure_cannot_publish_tool_success(tmp_path):
    workspace, step = setup(tmp_path)
    attempt = prepare(workspace, step)
    with capture_step(workspace, step, attempt_id=attempt) as outcome:
        capture_subflow("run yosys", "Success")
        outcome["ok"] = True
    finalize(workspace, step, attempt, "Imcomplete")
    pointer = json.loads((step.directory / "output/geometry/replay/manifest.json").read_text())
    assert pointer["status"] == "unavailable"


def test_geometry_reference_owns_content_identity_without_copying_side_files(tmp_path):
    source = tmp_path / "geometry"
    source.mkdir()
    (source / "nodes.bin").write_bytes(b"original")
    manifest = source / "geometry.manifest"
    manifest.write_text(
        "schema_version=1\n  clock_tree_meta = nodes.bin  \nclock_tree_nodes = nodes.bin\n"
    )
    result = reference_geometry(manifest)
    original = fingerprint(source / "nodes.bin")
    expected = {
        "manifest": "geometry.manifest",
        "clock_tree": True,
        "files": {
            "geometry.manifest": fingerprint(manifest),
            "nodes.bin": original,
        },
    }
    assert result == {"shared_geometry": expected}
    (source / "nodes.bin").write_bytes(b"changed")
    assert fingerprint(source / "nodes.bin") != original
    assert sorted(p.name for p in source.iterdir()) == ["geometry.manifest", "nodes.bin"]


def test_geometry_reference_fingerprints_instancing_wires_and_grids(tmp_path):
    manifest = write_manifest(tmp_path, epoch=7)
    epoch = tmp_path / "epochs/7"
    (epoch / "geometry.vias.txt").write_text("vias")
    with manifest.open("a") as stream:
        stream.write("vias=epochs/7/geometry.vias.txt\n")
    assert reference_geometry(manifest)["shared_geometry"]["files"] == {
        "geometry.manifest": fingerprint(manifest),
        **{f"epochs/7/{path.name}": fingerprint(path) for path in epoch.iterdir()},
    }


def test_missing_fresh_checklist_does_not_reuse_previous_success(tmp_path):
    workspace, step = setup(tmp_path)
    step.checklist.path.write_text('{"status":"ready","checklist":[]}')
    os.utime(step.checklist.path, ns=(1, 1))
    with capture_step(workspace, step) as outcome:
        capture_subflow("run yosys", "Success")
        outcome["ok"] = True
    root = step.directory / "output/geometry/replay"
    pointer = json.loads((root / "manifest.json").read_text())
    manifest = json.loads((root / pointer["manifest"]).read_text())
    assert manifest["result_checklist"]["status"] == "unavailable"


def test_only_explicit_compatible_baseline_is_compared():
    old = {
        "id": "instance_count",
        "value": 2,
        "unit": "count",
        "source": {"selector": "/Instances/all/num"},
    }
    timing = {"id": "wns", "value": -1, "unit": "ns", "corner": "slow"}
    baseline = {"source_step": "actual_input", "input_sha256": "a" * 64, "metrics": [old, timing]}
    values = [{**old, "value": 3}, {**timing, "value": 1, "corner": "fast"}]
    compared = attach_comparisons(values, baseline)
    assert compared[0]["comparison"]["delta"] == 1
    assert compared[1] == values[1]
    assert attach_comparisons(values, None) == values
    for invalid in [float("nan"), float("inf"), float("-inf")]:
        baseline["metrics"] = [{**old, "value": invalid}]
        assert attach_comparisons(values, baseline) == values


def test_failed_check_exposes_current_diagnostics_without_success_semantics(tmp_path, monkeypatch):
    from chipcompiler.replay.storage import atomic_json

    workspace, step = setup(tmp_path)
    step.name, step.tool = "drc", "ecc"
    step.output.geometry_manifest = tmp_path / "absent.manifest"
    step.input = SimpleNamespace(def_=tmp_path / "input.def")
    step.input.def_.touch()
    native = Mock(spec=["ecc", "close"])
    scene = {"die": {"kind": "die", "bbox": [0, 0, 100, 100]}}
    native.ecc.replay_geometry.return_value = json.dumps(scene)
    monkeypatch.setattr("chipcompiler.tools.ecc.runner.create_db_engine", lambda *_: native)
    attempt = prepare(workspace, step)
    with capture_step(workspace, step, attempt_id=attempt):
        atomic_json(
            step.directory / "data/drc/violation_map.json",
            [{"type": "short", "shape": [10, 20, 30, 40], "net": ["a", "b"]}],
        )
        capture_native(native)
        native.ecc.replay_geometry.assert_not_called()
    native.ecc.replay_geometry.assert_called_once_with()
    step.checklist.path.write_text('{"status":"blocked","checklist":[]}')
    finalize(workspace, step, attempt, "Incomplete", checklist_current=True)
    root = step.directory / "output/geometry/replay"
    pointer = json.loads((root / "manifest.json").read_text())
    manifest = json.loads((root / pointer["manifest"]).read_text())
    assert pointer["status"] == manifest["status"] == "diagnostic_only"
    assert manifest["flow_state"] == "Incomplete"
    assert manifest["frames"][-1]["state_domain"] == "analysis_complete"
    assert manifest["result_checklist"]["status"] == "blocked"
    assert manifest["analysis_view_count"] == 1
    assert manifest["geometry_detail"] == "physical_bounds"
    first = (root / pointer["manifest"]).parent / manifest["frames"][0]["path"]
    assert json.loads(first.read_text())["upsert"] == scene


def test_completion_ignores_bad_metrics_and_sanitizes_checklist(tmp_path):
    workspace, step = setup(tmp_path)
    step.analysis = SimpleNamespace(qor_metrics=tmp_path / "qor_metrics.json")
    with capture_step(workspace, step) as outcome:
        step.analysis.qor_metrics.write_text("{", encoding="utf-8")
        step.checklist.path.write_text(
            '{"checklist":[{"value":NaN,"detail":{"overflow":1e999}}]}', encoding="utf-8"
        )
        outcome["ok"] = True

    root = step.directory / "output/geometry/replay"
    pointer = json.loads((root / "manifest.json").read_text())
    manifest = json.loads((root / pointer["manifest"]).read_text())
    assert manifest["result_checklist"] == {
        "checklist": [{"value": None, "detail": {"overflow": None}}]
    }
    assert manifest["result_metrics"] == []
    assert all("qor_metrics.json:" in reason for reason in manifest["unavailable"])


def test_worker_seals_inventory_before_parent_completes(tmp_path, monkeypatch):
    from chipcompiler.replay import integrity as replay_integrity

    workspace, step = setup(tmp_path)
    attempt = prepare(workspace, step)
    with capture_step(workspace, step, attempt_id=attempt) as outcome:
        capture_subflow("run yosys", "Success")
        outcome["ok"] = True
    root = step.directory / "output/geometry/replay"
    manifest = root / f"attempts/{attempt}/manifest.json"
    files = json.loads(manifest.read_text())["files"]
    assert files
    inventory = Mock(side_effect=AssertionError("inventory must be sealed by the worker"))
    monkeypatch.setattr(replay_integrity, "inventory", inventory)
    finalize(workspace, step, attempt, "Success")
    assert json.loads(manifest.read_text())["files"] == files
    assert json.loads((root / "manifest.json").read_text())["status"] == "complete"
    inventory.assert_not_called()


@pytest.mark.parametrize(
    ("domain", "chunk", "embedded"), [(4, 0x000F, True), (4, 0x000E, False), (3, 0x000F, False)]
)
def test_reference_geometry_reports_embedded_clock_tree(tmp_path, domain, chunk, embedded):
    source = tmp_path / "design.edb"
    source.write_bytes(bundle_directory(chunk, domain=domain))
    assert reference_geometry(source) == {
        "shared_geometry": {
            "manifest": source.name,
            "files": {source.name: fingerprint(source)},
            "clock_tree": embedded,
        }
    }


def test_reference_geometry_preserves_non_v3_edb_and_display(tmp_path):
    source = tmp_path / "design.edb"
    source.write_bytes(b"EDB")
    display = tmp_path / "display.manifest"
    display.write_text("display.power=power.gdisplay\n")
    asset = tmp_path / "power.gdisplay"
    asset.write_bytes(b"power")

    assert reference_geometry(source, display=display) == {
        "shared_geometry": {
            "manifest": source.name,
            "files": {path.name: fingerprint(path) for path in (source, display, asset)},
            "clock_tree": False,
        }
    }
