"""Committed, synthetic ledger records. No tool process, project recovery or PDK."""

import hashlib
import json
from pathlib import Path

import pytest


def write_json(path: Path, doc: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(doc, sort_keys=True).encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _generation(path: Path, name: str, seconds: int, peak: int, attempt: str) -> dict:
    folder = path / f"result-{name}"
    digest = write_json(
        folder / ".generations" / attempt / "artifact-manifest.v1.json",
        {"attempt_id": attempt, "step_id": name, "files": []},
    )
    version = {"active_generation_id": attempt, "manifest_sha256": digest}
    write_json(folder / ".generations/head.json", {"step_id": name, **version})
    status = {"tool": "solver", "state": "Success", **version}
    write_json(folder / "state.json", {"step": name, **status})
    write_json(folder / "req.json", {"step": name, "attempt_id": attempt})
    write_json(
        folder / "analysis/qor_metrics.json",
        {
            "step": name,
            "tool": "solver",
            "status": "success",
            "schema_version": 3,
            "analysis_revision": "test-1",
            "metrics": [{"id": "die_area", "value": 600, "unit": "um^2", "scope": "final"}],
        },
    )
    return {
        "name": name,
        "directory": folder.name,
        **status,
        "resource_observation": {
            "step": name,
            "tool": "solver",
            "attempt_id": attempt,
            "elapsed_seconds": seconds,
            "peak_rss_bytes": peak * (1024**2),
            "status": "available",
            "evidence_complete": True,
            "scope": "isolated_worker_process_tree",
            "process_tree_isolated": True,
            "host_id": "private-host",
            "logical_cpu_count": 8,
            "method": "linux_proc_stat_rss_sum",
            "sample_count": 8,
            "missed_processes": 0,
        },
    }


@pytest.fixture
def chip_project(tmp_path):
    root = tmp_path / "chip"
    manifest: dict = {
        "schema_version": 1,
        "project_id": "project-A",
        "root_path": str(root),
        "workspaces": [],
    }

    def add(key="base", *, seconds=3, peak=11, attempt=None, source=None, steps=("synthesis",)):
        manifest["workspaces"].append(
            {
                "workspace_id": key,
                "workspace_path": str(root / key),
                "source_workspace_id": source,
                "start_step": steps[0],
                "end_step": steps[-1],
            }
        )
        write_json(root / "project.json", manifest)
        path = root / key
        flow = {
            "schema_version": 3,
            "run_id": f"run-{key}",
            "steps": [
                _generation(path, name, seconds, peak, f"{attempt or key}-{name}") for name in steps
            ],
        }
        write_json(path / "home/flow.json", flow)
        write_json(
            path / "home/engineering-snapshot.json",
            {
                "schemaVersion": 7,
                "workspaceId": key,
                "workspaceRevision": 2,
                "flow": flow,
                "workspaceSpec": {
                    "design": {"topModule": "counter"},
                    "pdk": {"name": "example"},
                    "flow": {"fromStepId": steps[0], "throughStepId": steps[-1]},
                },
            },
        )
        write_json(
            path / "home/checklist.json",
            {
                "schema_version": 3,
                "status": "passed",
                "checklist": [
                    {
                        "id": f"artifact.{name}.present",
                        "step": name,
                        "state": "pass",
                        "policy": "block",
                        "blocked": False,
                    }
                    for name in steps
                ],
            },
        )
        return path

    return root, add
