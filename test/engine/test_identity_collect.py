"""Optional hashing is local to a requested analysis run and never controls execution."""

import json
from types import SimpleNamespace

import pytest

from chipcompiler.engine.events import RunEventLog, events_path
from chipcompiler.engine.identity import process as process_identity
from chipcompiler.engine.identity import tools as tool_identity


def _observed(tmp_path):
    workspace = SimpleNamespace(
        directory=str(tmp_path),
        flow=SimpleNamespace(
            data={
                "steps": [
                    {"name": "synthesis", "tool": "yosys"},
                    {"name": "routing", "tool": "ecc"},
                ]
            }
        ),
    )
    sink = RunEventLog(workspace, "observed")
    sink.on_execution_started("rerun", ("routing",))
    sink.on_execution_finished("Success", None)
    events = events_path(tmp_path, "observed").read_text().splitlines()
    assert json.loads(events[-1])["data"]["status"] == "succeeded"
    return json.loads(events[0])["data"]


@pytest.mark.parametrize("setting", [None, "", "yes", "0", "1"])
def test_native_code_and_libraries_are_only_touched_when_requested(tmp_path, monkeypatch, setting):
    calls = []

    def tools(workspace, requested):
        calls.append(("native", requested))
        return {key: "e" * 64 for key in requested}

    def process(workspace):
        calls.append(("models", None))
        return {"schema_version": 1, "pdk_sha256": "a" * 64}

    monkeypatch.setattr(tool_identity, "native_identities", tools)
    monkeypatch.setattr(process_identity, "process_identities", process)
    monkeypatch.delenv("ECC_TUNING_VERIFY_INPUTS", raising=False)
    if setting is not None:
        monkeypatch.setenv("ECC_TUNING_VERIFY_INPUTS", setting)
    data = _observed(tmp_path)
    if setting != "1":
        assert not calls
        assert "tools" not in data and "process_identity" not in data
        return
    assert calls == [("native", {"yosys", "ecc"}), ("models", None)]
    assert data["tools"] == {"yosys": "e" * 64, "ecc": "e" * 64}
    assert data["tool_identity_schema"] == 1
    assert data["process_identity"]["pdk_sha256"] == "a" * 64


def test_unavailable_probe_is_advisory_and_never_leaks_paths(tmp_path, monkeypatch, caplog):
    def failed(*_args):
        raise OSError("private library /special/path")

    monkeypatch.setenv("ECC_TUNING_VERIFY_INPUTS", "1")
    monkeypatch.setattr(tool_identity, "native_identities", failed)
    monkeypatch.setattr(process_identity, "process_identities", failed)
    data = _observed(tmp_path)
    assert "tools" not in data and "process_identity" not in data
    assert "execution_budget" in data
    assert "/special/path" not in caplog.text and "/special/path" not in json.dumps(data)
