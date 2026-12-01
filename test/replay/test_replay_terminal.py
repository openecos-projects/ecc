"""Terminal placement keeps its flow boundary and captures the saved database."""

import json
from types import SimpleNamespace

from chipcompiler.data import EccStep, Workspace
from chipcompiler.replay import capture as replay
from chipcompiler.tools.ecc import metrics, runner


def test_terminal_capture_reloads_committed_geometry_without_routing(monkeypatch, tmp_path):
    capture = tmp_path / "output/geometry/replay/attempts/test/capture"
    capture.mkdir(parents=True)
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    step = EccStep(name="placement", tool="dreamplace")
    step.output.def_ = tmp_path / "placed.def"
    step.output.verilog = tmp_path / "placed.v"
    step.feature.db = feature = tmp_path / "place.db.json"
    step.analysis.qor_metrics = qor = tmp_path / "qor_metrics.json"
    originals = {feature: "original feature", qor: "original QoR"}
    for path, content in originals.items():
        path.write_text(content, encoding="utf-8")
    workspace = Workspace(directory=tmp_path)
    calls = []
    objects = {"inst:a": {"kind": "instance", "bbox": [20, 0, 30, 10]}}
    committed = SimpleNamespace(
        ecc=SimpleNamespace(replay_geometry=lambda: json.dumps(objects)),
        feature_sammry=lambda **kw: calls.append(("summary", kw["json_path"])),
        close=lambda: calls.append("close committed"),
    )
    original = SimpleNamespace(close=lambda: calls.append("close input"))

    def load(ws, saved):
        assert ws is workspace
        assert saved.input.def_ == step.output.def_
        assert saved.input.verilog == step.output.verilog
        calls.append("load committed")
        return committed

    monkeypatch.setattr(runner, "create_db_engine", load)

    def build_metrics(_workspace, saved):
        assert saved.feature.db == capture / "placement/placement.db.json"
        return {"Instance number": 1}

    def save_metrics(_workspace, saved, value):
        assert saved.analysis.qor_metrics == capture / "placement/metrics.json"
        calls.append(("metrics", value.data))
        saved.analysis.qor_metrics.write_text('{"metrics": [{"id": "instances", "value": 1}]}')
        return True

    monkeypatch.setattr(metrics, "build_metrics_db", build_metrics)
    monkeypatch.setattr(
        metrics,
        "save_qor_metrics",
        save_metrics,
    )
    replay.capture_placement_result(workspace, step, original)
    frame = json.loads((capture / "native-final.json").read_text())
    assert (frame["phase"], frame["state_domain"], frame["objects"]) == (
        "committed_database",
        "native_committed",
        objects,
    )
    assert calls == [
        "load committed",
        ("summary", capture / "placement/placement.db.json"),
        ("metrics", {"Instance number": 1}),
        "close committed",
    ]
    assert {path: path.read_text(encoding="utf-8") for path in originals} == originals
    from chipcompiler.replay.results import collect_results

    assert collect_results(step, capture.parent, 0)["result_metrics"] == [
        {"id": "instances", "value": 1}
    ]


def test_disabled_terminal_capture_never_touches_native_database(monkeypatch):
    monkeypatch.delenv("ECC_REPLAY_CAPTURE_DIR", raising=False)
    replay.capture_placement_result(None, None, None)


def test_missing_committed_database_marks_replay_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(runner, "create_db_engine", lambda *_: None)
    replay.capture_placement_result(Workspace(directory=tmp_path), EccStep(name="placement"), None)
    assert json.loads((tmp_path / "error.json").read_text()) == {
        "error": "Cannot load committed placement for Replay"
    }


def test_step_capture_reopens_committed_eccdb_snapshot(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from chipcompiler.tools.ecc.eccdb_module import EccDbModule

    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    step = EccStep(name="timing_optimization")
    step.output.db = tmp_path / "design.edb"
    objects = {"inst:a": {"kind": "instance", "bbox": [20, 0, 30, 10]}}
    native = Mock()
    native.replay_geometry.return_value = json.dumps(objects)
    module = EccDbModule(native)
    workspace = Workspace(directory=tmp_path)

    def load(ws, source):
        assert ws is workspace
        assert source.input.db == step.output.db
        return module

    monkeypatch.setattr(runner, "create_db_engine", load)
    replay.capture_step_database(workspace, step, final=True)

    native.replay_geometry.assert_called_once_with()
    assert module.eccdb_database is None
    frame = json.loads((tmp_path / "native-final.json").read_text())
    assert (frame["phase"], frame["objects"]) == ("committed_database", objects)
