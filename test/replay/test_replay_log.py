"""Frozen log bytes must belong to the same attempt and observation clock."""

import gzip
import json
import time
from pathlib import Path
from types import SimpleNamespace

from chipcompiler.replay.log import LogCapture


def test_append_capture_excludes_old_run_and_has_monotonic_offsets(tmp_path):
    source = tmp_path / "step.log"
    source.write_bytes(b"old run\n")
    attempt = tmp_path / "attempt"
    capture = LogCapture(source, attempt, time.monotonic_ns())
    with source.open("ab") as stream:
        stream.write("[INFO] iteration 30\n温度\n".encode())
    capture.poll()
    with source.open("ab") as stream:
        stream.write(b"[WARN] final\n")
    capture.thread.start()
    assert capture.finish() == {"log_index": "logs/index.json"}
    first_chunk = "[INFO] iteration 30\n温度\n".encode()
    contents = first_chunk + b"[WARN] final\n"
    index = json.loads((attempt / "logs/index.json").read_text())
    assert index["path"] == "logs/step.log.gz"
    assert index["encoding"] == "gzip"
    assert gzip.decompress((attempt / index["path"]).read_bytes()) == contents
    assert not capture.target.exists()
    assert len(index["observations"]) == 2
    first, last = index["observations"]
    assert first["elapsed_ns"] <= last["elapsed_ns"]
    assert (first["end_byte"], last["end_byte"]) == (len(first_chunk), len(contents))


def test_truncated_source_is_not_mixed_with_prior_bytes(tmp_path):
    source = tmp_path / "step.log"
    source.write_text("previous log")
    capture = LogCapture(source, tmp_path / "attempt", time.monotonic_ns())
    source.write_text("new")
    capture.thread.start()
    assert "log_unavailable" in capture.finish()
    assert not capture.target.exists()


def test_known_tool_truncate_captures_new_bytes_even_if_new_log_is_longer(tmp_path):
    from chipcompiler.replay.log import active_log, open_step_log

    source = tmp_path / "step.log"
    source.write_text("old run")
    capture = LogCapture(source, tmp_path / "attempt", time.monotonic_ns())
    token = active_log.set(capture)
    try:
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path)
        with open_step_log(alias / source.name) as output:
            output.write("this attempt only")
        capture.thread.start()
        assert "log_index" in capture.finish()
        assert (
            gzip.decompress((capture.directory / "logs/step.log.gz").read_bytes())
            == b"this attempt only"
        )
    finally:
        active_log.reset(token)


def test_missing_and_external_logs_are_optional(tmp_path):
    workspace = SimpleNamespace(directory=tmp_path)
    assert LogCapture.start(workspace, SimpleNamespace(), tmp_path / "a", 0) is None
    link = tmp_path / "broken.log"
    link.symlink_to(tmp_path.parent / "missing.log")
    step = SimpleNamespace(log=SimpleNamespace(file=link))
    assert LogCapture.start(workspace, step, tmp_path / "a", 0) is None
    step = SimpleNamespace(log=SimpleNamespace(file=tmp_path / "../escape.log"))
    assert LogCapture.start(workspace, step, tmp_path / "a", 0) is None


def test_capture_cap_and_integrity_include_frozen_logs(tmp_path, monkeypatch):
    from chipcompiler.replay import log as replay_log
    from chipcompiler.replay.integrity import inventory

    monkeypatch.setattr(replay_log, "MAX_BYTES", 6)
    source = tmp_path / "step.log"
    source.touch()
    capture = LogCapture(source, tmp_path / "attempt", time.monotonic_ns())
    source.write_bytes(b"first\nsecond\n")
    capture.thread.start()
    capture.finish()
    index = json.loads((capture.directory / "logs/index.json").read_text())
    assert index["truncated"] is True
    assert gzip.decompress((capture.directory / "logs/step.log.gz").read_bytes()) == b"first\n"
    (capture.directory / "logs/external").symlink_to(source)
    assert set(inventory(capture.directory)) == {"logs/step.log.gz", "logs/index.json"}


def test_disabled_replay_never_starts_log_observer(tmp_path, monkeypatch):
    from chipcompiler.replay.capture import capture_step

    def unexpected(*args):
        raise AssertionError("Disabled Replay must not observe logs")

    monkeypatch.setattr(LogCapture, "start", unexpected)
    workspace = SimpleNamespace(
        directory=tmp_path, parameters=SimpleNamespace(data={"replay": {"enabled": False}})
    )
    step = SimpleNamespace(
        name="placement",
        tool="dreamplace",
        output=SimpleNamespace(geometry=tmp_path / "output/geometry"),
        log=SimpleNamespace(file=tmp_path / "log/place.log"),
    )
    with capture_step(workspace, step) as outcome:
        outcome["ok"] = True
    assert not (tmp_path / "output/geometry/replay/attempts").exists()


def test_features_are_frozen_with_source_freshness(tmp_path):
    from chipcompiler.replay.results import collect_results

    feature = tmp_path / "feature"
    feature.mkdir()
    source = feature / "pre_floorplan.db.json"
    source.write_text('{"Design Layout":{"die_area":42}}')
    step = SimpleNamespace(name="pre_floorplan", tool="ecc", feature=SimpleNamespace(dir=feature))
    attempt = tmp_path / "attempt"
    result = collect_results(step, attempt, source.stat().st_mtime_ns, tmp_path)
    assert result["result_feature_files"] == ["subflows/results/features/db.json"]
    assert (attempt / result["result_feature_files"][0]).read_bytes() == source.read_bytes()
    stale = collect_results(step, tmp_path / "other", source.stat().st_mtime_ns + 1, tmp_path)
    assert stale.get("result_feature_files", []) == []


def test_complete_attempt_publishes_log_index_with_geometry(tmp_path):
    import os

    from chipcompiler.replay.capture import capture_step

    source = tmp_path / "log/place.log"
    source.parent.mkdir()
    source.write_text("previous run\n")
    workspace = SimpleNamespace(
        directory=tmp_path, parameters=SimpleNamespace(data={"replay": {"enabled": True}})
    )
    step = SimpleNamespace(
        name="placement",
        tool="dreamplace",
        output=SimpleNamespace(geometry=tmp_path / "output/geometry"),
        log=SimpleNamespace(file=source),
    )
    with capture_step(workspace, step) as outcome:
        with source.open("a") as stream:
            stream.write("[INFO] iteration 30\n[INFO] completed\n")
        sample = {
            "sequence": 0,
            "elapsed_ns": 100,
            "phase": "committed_database",
            "subflow": "save data",
            "state_domain": "native_committed",
            "objects": {},
        }
        (Path(os.environ["ECC_REPLAY_CAPTURE_DIR"]) / "final.json").write_text(json.dumps(sample))
        outcome["ok"] = True
    root = step.output.geometry / "replay"
    pointer = json.loads((root / "manifest.json").read_text())
    manifest = json.loads((root / pointer["manifest"]).read_text())
    attempt = (root / pointer["manifest"]).parent
    assert pointer["status"] == "complete"
    assert manifest["log_index"] == "logs/index.json"
    assert (
        gzip.decompress((attempt / "logs/step.log.gz").read_bytes())
        == b"[INFO] iteration 30\n[INFO] completed\n"
    )
    assert "logs/index.json" in manifest["files"]


def test_log_thread_start_failure_closes_spool(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from chipcompiler.replay import log as replay_log

    source = tmp_path / "step.log"
    stream = Mock()
    monkeypatch.setattr(Path, "open", Mock(return_value=stream))
    monkeypatch.setattr(
        replay_log.threading.Thread, "start", Mock(side_effect=RuntimeError("cannot start"))
    )
    workspace = SimpleNamespace(directory=tmp_path)
    step = SimpleNamespace(log=SimpleNamespace(file=source))

    assert LogCapture.start(workspace, step, tmp_path / "attempt", 0) is None
    stream.close.assert_called_once()


def test_log_reader_timeout_leaves_spool_with_reader(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from chipcompiler.replay.integrity import inventory

    capture = LogCapture(tmp_path / "step.log", tmp_path / "attempt", 0)
    thread = Mock()
    monkeypatch.setattr(capture, "thread", thread)
    try:
        assert capture.finish() == {
            "log_unavailable": "Replay log reader did not stop within 5 seconds"
        }
        thread.join.assert_called_once_with(timeout=5.0)
        assert not capture.stream.closed
        assert inventory(capture.directory) == {}
    finally:
        capture.stream.close()


def test_relative_log_rewrite_uses_workspace_and_unexpected_reader_errors_are_optional(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from chipcompiler.replay.log import active_log, rewriting_log

    working_dir = tmp_path / "work"
    working_dir.mkdir()
    source = working_dir / "step.log"
    source.write_text("old")
    workspace = SimpleNamespace(directory=working_dir)
    step = SimpleNamespace(log=SimpleNamespace(file=Path("step.log")))
    capture = LogCapture.start(workspace, step, tmp_path / "attempt", 0)
    assert capture is not None
    monkeypatch.chdir(tmp_path)
    token = active_log.set(capture)
    try:
        with rewriting_log(Path("step.log")):
            source.write_text("new")
        assert (capture.offset, capture.identity) == (0, None)
    finally:
        active_log.reset(token)

    monkeypatch.setattr(capture, "poll", Mock(side_effect=RuntimeError("reader fault")))
    assert capture.finish() == {"log_unavailable": "reader fault"}
    assert capture.stream.closed
