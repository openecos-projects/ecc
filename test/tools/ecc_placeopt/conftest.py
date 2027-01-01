"""Local PlaceOpt workspaces use the shipped templates and real physical step layout."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, Workspace
from chipcompiler.data.pdk.profile_catalog import liberty_path
from chipcompiler.data.tool.manifests import get_tool_manifest
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools import ecc_placeopt
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc_placeopt import adapter
from test.tools.ecc_placeopt._managed import gpu_failure, result_report, write_placement_outputs


@pytest.fixture
def isolated_runtime(tmp_path, monkeypatch):
    for key in (
        "ECC_PLACEOPT_BINARY",
        "CHIPCOMPILER_ECC_PLACEOPT_ROOT",
        "CHIPCOMPILER_RUNTIME_ROOT",
        "ECOS_RUNTIME_ROOT",
        "_MEIPASS",
        "ECOS_ATTEMPT_ID",
        "ECOS_ROOT_EXECUTION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python/bin/python"))
    monkeypatch.setenv("PATH", str(tmp_path / "path/bin"))


@pytest.fixture(params=[False, True], ids=["source", "frozen"])
def parent_env(request, tmp_path, monkeypatch, isolated_runtime):
    if request.param:
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    return {
        "LD_LIBRARY_PATH": "/injected",
        "LD_LIBRARY_PATH_ORIG": "/external",
        "LD_PRELOAD": "/external/lib.so",
        "DYLD_LIBRARY_PATH": "/external",
        "DYLD_INSERT_LIBRARIES": "/external/lib.dylib",
        "PYTHONPATH": "/external/python",
        "PYTHONHOME": "/external",
        "ECOS_ATTEMPT_ID": "parent-attempt",
        "ECOS_CRASH_PIPE_FD": "9",
        "ECOS_TOOL_RESULT_PATH": "parent.json",
        "ECOS_TOOL_RESULT_DIR_FD": "42",
        "ECOS_TOOL_RESULT_FILENAME": "old.json",
    }


@pytest.fixture
def binary(tmp_path, monkeypatch, isolated_runtime):
    path = tmp_path / "install/bin/ecc-placeopt"
    path.parent.mkdir(parents=True)
    path.touch()
    path.chmod(0o755)
    monkeypatch.setenv("ECC_PLACEOPT_BINARY", str(path))
    return path


@pytest.fixture
def installed_binary(binary):
    manifest = binary.parents[1] / "share/ecc-placeopt/build-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": "2.3.1", "cuda_enabled": True}))
    return binary


@pytest.fixture
def pinned_opensta_manifest(installed_binary):
    """OpenSTA build-manifest.json from the b252a2ce install schema."""
    commit = "b252a2ce25a9bacbdfd2bec48a23c39e9f041aaf"
    manifest = installed_binary.parents[1] / "share/ecc-placeopt/build-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "version": "0.1.0",
                "git_commit": commit,
                "placeopt_commit": commit,
                "ecc_tools_commit": "ca03b83f6959a8f70ab00fd153795ef9b5c4e71f",
                "ecc_tools_placeopt_api_version": 2,
                "sta_backend": "opensta",
                "opensta_linked": True,
                "timing_backend_capabilities": ["opensta", "ista_inc"],
                "profile": "cpu-opensta",
                "cuda_enabled": False,
            }
        )
    )
    return manifest


@pytest.fixture
def workspace(tmp_path, monkeypatch, request):
    monkeypatch.setenv("ECC_THREADS", "3")
    root = tmp_path / "pdk"
    root.mkdir()
    pdk = PDK(
        name="ics55",
        version=getattr(request, "param", ""),
        root=root,
        tech=root / "tech.lef",
        lefs=[root / "cells.lef"],
        libs=[root / "cells.lib"],
    )
    config = {key: tmp_path / f"{key}.json" for key in ("db", "routing", "cts", "sta", "rcx")}
    config["macro_location"] = tmp_path / "macro.tcl"
    templates = Path(ecc_placeopt.__file__).parent / "configs"
    for key, filename in (("placeopt", "placement.json"), ("optimization", "optimization.json")):
        config[key] = tmp_path / filename
        config[key].write_text(json.dumps(tool_config(templates, filename, pdk)))
    return Workspace(
        directory=tmp_path,
        design=OriginDesign(name="chip", top_module="core"),
        pdk=pdk,
        config=config,
    )


@pytest.fixture
def wcl_library(workspace):
    path = workspace.pdk.root / liberty_path("SVT", "ss_v1p08_-40c")
    path.parent.mkdir(parents=True)
    sta = workspace_config_paths(workspace.directory)["sta"]
    workspace.config["sta"] = sta
    sta.parent.mkdir(exist_ok=True)
    sta.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "temperature": 25, "path": [str(workspace.pdk.libs[0])]},
                    {"corner": "MAX", "temperature": 125, "path": ["max.lib"]},
                    {"corner": "WCL", "temperature": -40, "path": [str(path)]},
                ],
                "signoff": [{"TYP": ["TYPICAL"], "MAX": ["Cworst"], "WCL": ["Cbest", "Cworst"]}],
            }
        )
    )
    workspace.pdk.sdc = workspace.directory / "custom.sdc"
    workspace.pdk.sdc.touch()
    return path


@pytest.fixture
def make_step(workspace):
    def make(name):
        root = workspace.directory
        step = ecc_placeopt.build_step(
            workspace, name, root / "seed.def", root / "seed.v", step_directory=root / name
        )
        ecc_placeopt.build_step_space(step)
        return step

    return make


@pytest.fixture
def step(make_step):
    return make_step("placement")


@pytest.fixture
def db_engine(monkeypatch):
    engine = Mock(spec=["close", "feature_placement_map"])
    monkeypatch.setattr(ecc_runner, "create_db_engine", Mock(return_value=engine))
    monkeypatch.setattr(ecc_runner, "save_data", Mock(return_value=True))
    return engine


@pytest.fixture
def tool(monkeypatch, isolated_runtime):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=AssertionError("unmanaged process")))
    manifest = get_tool_manifest("placeopt")
    assert manifest is not None
    return adapter.PlaceOptToolAdapter(manifest)


@pytest.fixture
def managed():
    return Mock(spec=ProcessManagedToolRunner)


@pytest.fixture
def request_data(tmp_path):
    stage = tmp_path / "gpu"
    argv = ("ecc-placeopt", "--output-def", str(stage / "out.def"))
    return {
        "staging_dir": stage,
        "attempt_id": "attempt",
        "root_execution_id": "root",
        "argv": argv,
        "cpu_fallback_argv": (*argv, "--set", "gpu=0"),
        "backend": "gpu",
        "expects_tool_result_json": True,
    }


@pytest.fixture
def placement_telemetry():
    return {
        "completed": True,
        "executed_gp": True,
        "terminal_stage": "legalize",
        "legal": True,
        "legal_violations": 0,
        "hold_margin_effective_ns": 0.11,
    }


@pytest.fixture
def placement_runner(managed, placement_telemetry):
    """Simulate a host where only CPU execution succeeds."""

    def invoke(spec):
        if spec.backend == "gpu":
            return gpu_failure(spec)
        write_placement_outputs(spec, placement_telemetry)
        return result_report(spec)

    managed.invoke.side_effect = invoke
    return managed
