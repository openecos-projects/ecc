"""Small committed generations with a real catalogue and real TOML serialization."""

import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.data.config_params.scope import is_step_scoped, step_key
from chipcompiler.data.parameter_schema import list_schemas
from chipcompiler.data.tool.config_reads import step_config_reads
from chipcompiler.data.workspace.config import render_workspace_config
from chipcompiler.data.workspace.paths import workspace_config_paths


def _write(path: Path, value: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _step(root: Path, name: str, tool: str, projected: dict, explicit: dict, pdk: str) -> dict:
    generation = f"run-{name}"
    folder = root / f"custom_{name}"
    manifest = _write(
        folder / ".generations" / generation / "artifact-manifest.v1.json",
        {"files": [], "attempt_id": generation, "step_id": name},
    )
    head = {"active_generation_id": generation, "manifest_sha256": manifest}
    _write(folder / ".generations/head.json", {"step_id": name, **head})
    state = {"tool": tool, "state": "Success", **head}
    _write(folder / "state.json", {"step": name, **state})
    _write(folder / "req.json", {"step": name, "tool": tool, "attempt_id": generation})
    records = []
    configs = {}
    for schema in list_schemas():
        if not (schema.workspace_wide or schema.applies_to(name)):
            continue
        param = schema.param
        key = step_key(name, param) if is_step_scoped(schema) else param
        default = schema.default_for(pdk)
        value = explicit.get(key, default)
        projected[key] = value
        records.append(
            {
                "param": param,
                "value": value,
                "default": default,
                "source": "workspace" if key in explicit else "default",
            }
        )
        for target in schema.config_targets:
            if any(
                read.overlaps(target.config_key, target.json_path)
                for read in step_config_reads(name, tool)
            ):
                config = configs.setdefault(target.config_key, {})
                path = ".".join(target.json_path)
                if key in explicit or schema.fork or path not in config:
                    config[path] = target.render(value)
    _write(
        folder / "params.json",
        {"step": name, "tool": tool, "parameters": records, "config": configs},
    )
    return {"name": name, "directory": folder.name, **state}


@pytest.fixture
def parameter_workspace(tmp_path):
    def make(
        name="example",
        *,
        placement_resolver=None,
        explicit: dict | None = None,
        extra_steps: dict[str, str] | None = None,
        pdk="test_pdk",
    ) -> Workspace:
        root = tmp_path / name
        payload = {
            "design": "tiny",
            "pdk": pdk,
            "frequency_max": 125.0,
            "sdc": {"primary_clocks": "create_clock -name clk -period 8 [get_ports {clk}]\n"},
            "core": {"utilitization": 0.48},
            "_param_sources": {"floorplan.core_util": "cli"},
            "workspace_param_overrides": [
                {"key": "floorplan.core_util", "baseline": 0.63, "value": 0.48}
            ],
            "step_params": {"placement": {"place.target_density": 0.52}},
        }
        readings = {
            "design.frequency_mhz": 125.0,
            "floorplan.core_util": 0.48,
            "placement:place.target_density": 0.52,
            "timing_opt.hold_margin": 0.09,
            **(explicit or {}),
        }
        _write(root / "home/cli-param-overrides.json", {"floorplan.core_util": 0.63})
        (root / "home/params.toml").write_bytes(render_workspace_config(root, payload))
        _write(workspace_config_paths(root)["dreamplace"], {"target_density": 0.31})
        projected = {}
        flow = {
            "schema_version": 3,
            "steps": [
                _step(root, step, tool, projected, readings, pdk)
                for step, tool in {
                    "synthesis": "yosys",
                    "pre_floorplan": "ecc",
                    "placement": "dreamplace",
                    "timing_optimization": "sizer",
                    "routing": "ecc",
                    "sta": "ecc",
                    **(extra_steps or {}),
                }.items()
            ],
        }
        _write(root / "home/flow.json", flow)
        _write(
            root / "home/engineering-snapshot.json",
            {
                "workspaceId": name,
                "workspaceRevision": 12,
                "flow": flow,
                "workspaceSpec": {"parameters": projected, "pdk": {"familyId": pdk}},
            },
        )
        return Workspace(
            root,
            name,
            {},
            {"base_design": {"frequency_mhz": 125.0}},
            project_params={"floorplan": {"core_util": 0.55}},
            placement_resolver=placement_resolver,
        )

    return make
