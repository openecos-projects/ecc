"""Tiny archival records. No EDA process or installation state is involved."""

import hashlib
import json

import pytest

from chipcompiler.analysis.quality.reader import Workspace


def _write(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def _step(root, name, feature):
    attempt = f"generation-{root.name}-{name}"
    folder = root / name
    manifest = b"{}"
    result = {
        "tool": "route_engine",
        "state": "Success",
        "active_generation_id": attempt,
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
    }
    _write(folder, ".generations/head.json", {**result, "step_id": name})
    _write(folder, f".generations/{attempt}/artifact-manifest.v1.json", manifest.decode())
    _write(folder, "state.json", {**result, "step": name})
    _write(folder, f"feature/{name}.step.json", feature)
    return {**result, "name": name, "directory": name}


@pytest.fixture
def archive(tmp_path):
    def build(name, *, emir=None):
        root = tmp_path / name
        _write(root, "origin/rtl/design.v", "module top(); endmodule")
        _write(root, "origin/filelist.f", "rtl/design.v")
        _write(root, "origin/pre_CTS/budget.tcl", "create_clock -period 7 port_in")
        _write(root, "origin/post_CTS/budget.tcl", "create_clock -period 7 port_in")
        timing = {
            "sta": {
                "loaded_corners": ["cold_m10/rc1", "hot_100/rc2"],
                "signoff_metrics": {
                    "schema_version": 1,
                    "coverage": {"status": "pass", "expected_count": 2, "available_count": 2},
                },
            }
        }
        power = {
            "corner": "cold",
            "temp": -10,
            "rc": "rc1",
            "operating_voltage_v": 1,
            "power_summary": {"schema_version": 1},
            "vcd_used": "test.vcd",
            "vcd_sha256": "c" * 64,
        }
        steps = [_step(root, "sta", timing), _step(root, "power_analysis", power)]
        if emir is not None:
            steps.append(_step(root, "emir", emir))
        flow = {
            "steps": steps,
            "schema_version": 3,
            "build_commit": "a" * 40,
            "tools": {"route_engine": "b" * 64},
            "run_id": "recorded",
        }
        pdk = f"/mounted/{name}/release"
        snapshot = {
            "workspaceId": name,
            "workspaceRevision": 11,
            "flow": flow,
            "parameters": {"sdc": {"primary_clocks": "create_clock -period 7 port_in"}},
            "workspaceSpec": {
                "inputMode": "rtl",
                "design": {"topModule": "top", "clockPort": "port_in"},
                "pdk": {"familyId": "process", "version": "r2", "commit": "d" * 40},
                "parameters": {
                    "sta.liberty": [
                        {
                            "corner": "cold",
                            "temperature": -10,
                            "path": [f"{pdk}/cold.lib"],
                            "sha256": ["3" * 64],
                        },
                        {
                            "corner": "hot",
                            "temperature": 100,
                            "path": [f"{pdk}/hot.lib"],
                            "sha256": ["4" * 64],
                        },
                    ],
                    "sta.signoff": [{"cold": ["rc1"], "hot": ["rc2"]}],
                    "place.random_seed": 124,
                },
            },
            "workspaceBindings": {"pdk": {"root": pdk}},
            "metrics": [{"id": "sta_setup_wns", "corner": "hot_100/rc2"}],
        }
        _write(root, "home/flow.json", flow)
        _write(root, "home/engineering-snapshot.json", snapshot)
        _write(root, "home/qor_report.json", {"schema_version": 3})
        events = [
            {
                "run_id": "recorded",
                "event": "run.started",
                "data": {
                    "ecc_version": "v1",
                    "steps": [step["name"] for step in steps],
                    "execution_budget": {
                        "threads": 6,
                        "explicit_threads": True,
                        "parallel_enabled": True,
                        "max_parallel_steps": 2,
                    },
                },
            }
        ]
        for step in steps:
            events.append(
                {
                    "run_id": "recorded",
                    "event": "step.finished",
                    "step": step["name"],
                    "tool": step["tool"],
                    "data": {
                        "status": "success",
                        "active_generation_id": step["active_generation_id"],
                    },
                }
            )
        _write(root, "log/recorded.events.jsonl", "\n".join(map(json.dumps, events)))
        return Workspace(root, name, {}, {})

    return build
