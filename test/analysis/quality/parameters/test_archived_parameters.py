"""Relocated file parameters require a recorded root and matching sealed outputs."""

import json
import os
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.parameters import parameter_snapshot
from chipcompiler.analysis.quality.parameters.values import Fingerprints
from chipcompiler.analysis.quality.project import Project
from chipcompiler.data.handshake.messages import DesignFiles, ResponseStatus, StepResponse
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.storage.artifacts.handshake import write_response
from chipcompiler.storage.generation.store import GenerationStore

KEY = "emir.technology_file_path"
FILE = Path("config/private/profile.tech")


def _write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))


def _seal(folder, step, origin):
    (folder / ".generations").rename(folder / "stub")
    attempt = step["active_generation_id"]
    store = GenerationStore(folder, step["name"])
    staging = store.prepare_staging(attempt)
    design = DesignFiles()
    if origin:
        relative = Path("output/layout.def")
        (staging / "output").mkdir()
        (staging / relative).write_bytes(b"layout")
        design = DesignFiles(def_=origin / folder.name / relative)
    write_response(
        staging,
        StepResponse(
            step=step["name"],
            tool=step["tool"],
            attempt_id=attempt,
            status=ResponseStatus.SUCCESS,
            design=design,
            design_states=frozenset(),
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    step["manifest_sha256"] = store.commit_generation(attempt).head.manifest_sha256
    _write(folder / "state.json", {"step": step["name"], **step})
    request = folder / "req.json"
    stamp = request.stat()
    _write(
        request,
        {
            "workspace_directory": str(folder.parent),
            "step_directory": folder.name,
            "step": step["name"],
            "tool": step["tool"],
            "attempt_id": attempt,
        },
    )
    # This is still the original request, predating its measured parameters.
    os.utime(request, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))


@pytest.fixture
def copy_project(parameter_workspace, tmp_path):
    def make(*, conflict=False, empty=False):
        old = tmp_path / "run"
        ws = parameter_workspace(
            old.name, explicit={KEY: str(old / FILE)}, extra_steps={"emir": "ecc"}
        )
        (old / FILE).parent.mkdir(parents=True)
        (old / FILE).write_bytes(b"process configuration")
        flow = ws.flow
        flow["run_id"] = "trial"
        start = {"event": "run.started", "run_id": "trial", "data": {"steps": []}}
        events = [start]
        for step in flow["steps"]:
            name = step["name"]
            origin = old if not conflict or name != "emir" else tmp_path / "foreign"
            _seal(old / step["directory"], step, None if empty else origin)
            start["data"]["steps"].append(name)
            events.append(
                {
                    "event": "step.finished",
                    "run_id": "trial",
                    "step": name,
                    "tool": step["tool"],
                    "data": {
                        "status": "success",
                        "active_generation_id": step["active_generation_id"],
                    },
                }
            )
        _write(old / "home/flow.json", flow)
        _write(old / "home/engineering-snapshot.json", {**ws.snapshot, "flow": flow})
        _write(old / "log/trial.run.json", {"run_id": "trial", "workspace_id": old.name})
        (old / "log/trial.events.jsonl").write_text("\n".join(map(json.dumps, events)))
        _write(
            tmp_path / "project.json",
            {
                "schema_version": 1,
                "root_path": str(tmp_path),
                "workspaces": [{"workspace_id": old.name, "workspace_path": str(old)}],
            },
        )
        original = parameter_snapshot(Project(tmp_path).workspace(old.name))
        assert original.complete
        moved = tmp_path / "copy"
        moved.mkdir()
        old.rename(moved / old.name)
        (tmp_path / "project.json").rename(moved / "project.json")
        return old, moved, original

    return make


def test_verified_copy_matches_original_without_opening_the_original(copy_project):
    old, moved, original = copy_project()
    (old / FILE).parent.mkdir(parents=True)
    (old / FILE).write_bytes(b"different replacement")
    ws = Project(moved).workspace(old.name)
    assert parameter_snapshot(ws) == original
    assert ws.unchanged()
    encoded = Fingerprints(ws)
    schema = lookup_schema(KEY)
    assert schema is not None
    local = str(ws.path / FILE)
    previous = str(old / FILE)
    assert encoded.comparable({"list": [previous]}, schema) == encoded.comparable(
        {"list": [local]}, schema
    )
    assert encoded.comparable(str(moved / "another" / FILE), schema) != original.values[KEY]
    (ws.path / FILE).write_bytes(b"updated configuration")
    assert not ws.unchanged()
    changed = parameter_snapshot(Project(moved).workspace(old.name))
    assert changed.complete and changed.values[KEY] != original.values[KEY]


@pytest.mark.parametrize(
    "fault",
    [
        "unrelated",
        "empty",
        "forged_root",
        "stale_snapshot",
        "duplicate",
        "archived",
        "wrong_run",
        "omitted_start",
        "omitted_step",
        "missing_request",
        "wrong_request",
        "damaged_manifest",
        "damaged_response",
        "missing_file",
        "linked_file",
        "linked_folder",
    ],
)
def test_incomplete_archive_never_certifies_local_files(copy_project, fault):
    old, moved, _ = copy_project(conflict=fault == "unrelated", empty=fault == "empty")
    root = moved / old.name
    folder = root / "custom_emir"
    sealed = folder / ".generations/run-emir"
    file = root / FILE
    if fault == "wrong_run":
        _write(root / "log/trial.run.json", {"run_id": "another", "workspace_id": old.name})
    elif fault in ("omitted_start", "omitted_step"):
        log = root / "log/trial.events.jsonl"
        events = [json.loads(line) for line in log.read_text().splitlines()]
        events[0]["data"]["steps"].remove("emir")
        if fault == "omitted_step":
            events = [event for event in events if event.get("step") != "emir"]
        log.write_text("\n".join(map(json.dumps, events)))
    elif fault == "missing_request":
        (folder / "req.json").unlink()
    elif fault == "wrong_request":
        request = folder / "req.json"
        _write(request, {**json.loads(request.read_text()), "workspace_directory": str(root)})
    elif fault in ("damaged_manifest", "damaged_response"):
        path = sealed / ("rsp.json" if fault == "damaged_response" else "artifact-manifest.v1.json")
        path.chmod(0o644)
        path.write_bytes(path.read_bytes() + b" ")
    elif fault == "missing_file":
        file.unlink()
    elif fault in ("linked_file", "linked_folder"):
        target = file if fault == "linked_file" else file.parent
        destination = moved / "external"
        target.rename(destination)
        target.symlink_to(destination, target_is_directory=destination.is_dir())
    ws = Project(moved).workspace(old.name)
    if fault == "stale_snapshot":
        ws.snapshot["workspaceId"] = "wrong"
    elif fault == "duplicate":
        ws.project["workspaces"].append(dict(ws.entry))
    elif fault == "archived":
        ws.entry["status"] = "archived"
    elif fault == "forged_root":
        ws.project["root_path"] = str(moved)
    result = parameter_snapshot(ws)
    assert not result.complete and KEY not in result.values


def test_old_root_requires_exact_path_components(copy_project):
    old, moved, original = copy_project()
    encoded = Fingerprints(Project(moved).workspace(old.name))
    schema = lookup_schema(KEY)
    assert schema is not None
    for suffix in ("config/../config", "config/.", "config/", "config\\", "config\0"):
        value = f"{old}/{suffix}/private/profile.tech"
        assert encoded.comparable(value, schema) is MISSING
    similar = str(old) + "-side/" + str(FILE)
    assert encoded.comparable(similar, schema) != original.values[KEY]
