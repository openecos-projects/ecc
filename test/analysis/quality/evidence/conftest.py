"""Small on-disk generations exercise the same reader as the public report."""

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.analysis.qor.metrics_contract import QOR_METRICS_SCHEMA_VERSION
from chipcompiler.analysis.quality.reader import Workspace


def _write(path: Path, value: object) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value).encode()
    if path.suffix == ".gz":
        data = gzip.compress(data)
    path.write_bytes(data)
    return data


@pytest.fixture
def evidence_workspace(tmp_path):
    def make(
        features: dict[str, dict],
        *,
        details: dict[str, object] | None = None,
        layouts: dict[str, dict] | None = None,
        metrics: dict[str, list] | None = None,
    ) -> Workspace:
        steps = []
        for name, feature in features.items():
            directory = tmp_path / name
            generation = f"attempt-{name}"
            root = directory / ".generations"
            manifest = _write(root / generation / "artifact-manifest.v1.json", {"files": []})
            current = {
                "active_generation_id": generation,
                "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            }
            _write(root / "head.json", {"step_id": name, **current})
            state = {"tool": "ecc", "state": "Success", **current}
            _write(directory / "state.json", {"step": name, **state})
            steps.append({"name": name, "directory": name, **state})
            _write(directory / "feature" / f"{name}.step.json", feature)
            if details and name in details:
                _write(directory / feature["detail_artifact"], details[name])
            if layouts and name in layouts:
                _write(
                    directory / "feature" / f"{name}.db.json",
                    {
                        "Design Information": {"design_name": "example_top"},
                        "Design Layout": {
                            "die_bounding_width": 10,
                            "die_bounding_height": 20,
                            **layouts[name],
                        },
                    },
                )
            if metrics and name in metrics:
                _write(
                    directory / "analysis/qor_metrics.json",
                    {
                        "schema_version": QOR_METRICS_SCHEMA_VERSION,
                        "step": name,
                        "tool": "ecc",
                        "status": "success",
                        "metrics": metrics[name],
                    },
                )
        _write(tmp_path / "home/flow.json", {"schema_version": 3, "steps": steps})
        return Workspace(tmp_path, "example", {}, {})

    return make
