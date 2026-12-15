import gzip
import importlib.util
import json
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def _step_worker_double(monkeypatch, request):
    if request.node.get_closest_marker("real_step_worker") is not None:
        return
    from chipcompiler.engine.step import execution as step_execution
    from test.engine.step_execution_double import execute_in_process

    monkeypatch.setattr(step_execution, "_execute_in_worker", execute_in_process)


def _load_complete_ics55_pdk_available():
    spec = importlib.util.spec_from_file_location("pdk_runtime", TEST_DIR / "pdk_runtime.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load pdk_runtime from {TEST_DIR}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.complete_ics55_pdk_available


complete_ics55_pdk_available = _load_complete_ics55_pdk_available()

FILELIST_INTEGRATION_PREFIX = "test/data/test_workspace_filelist.py::TestCreateWorkspaceIntegration"

PDK_REQUIRED_TESTS = {
    f"{FILELIST_INTEGRATION_PREFIX}::test_workspace_with_filelist": "",
    f"{FILELIST_INTEGRATION_PREFIX}::test_workspace_with_nested_filelist": "",
    "test/integration/test_rtl2gds_flow.py::test_ics55_gcd": "",
}


def pytest_collection_modifyitems(config, items):
    repo_root = str(config.rootpath)
    skip_missing_pdk = pytest.mark.skip(reason="complete ICS55 PDK is not available")
    for item in items:
        pdk_root = PDK_REQUIRED_TESTS.get(item.nodeid)
        if pdk_root is None:
            continue
        if pdk_root:
            pdk_root = f"{repo_root}/{pdk_root}"
        if not complete_ics55_pdk_available(pdk_root, release="v2"):
            item.add_marker(skip_missing_pdk)


def create_minimal_ics55_pdk(root, release="v2"):
    root = Path(root)
    tech_path = root / "prtech" / "techLEF" / "N551P6M_ecos.lef"
    tech_path.parent.mkdir(parents=True, exist_ok=True)
    tech_path.write_text("VERSION 5.8 ;\n")

    if release == "v1":
        stdcell_root = root / "IP" / "STD_cell" / "ics55_LLSC_H7C_V1p10C100"
        for flavor in ("ics55_LLSC_H7CR", "ics55_LLSC_H7CL", "ics55_LLSC_H7CH"):
            lef_path = stdcell_root / flavor / "lef" / f"{flavor}_ecos.lef"
            lef_path.parent.mkdir(parents=True, exist_ok=True)
            lef_path.write_text("VERSION 5.8 ;\n")

            lib_path = stdcell_root / flavor / "liberty" / f"{flavor}_ss_rcworst_1p08_125_nldm.lib"
            lib_path.parent.mkdir(parents=True, exist_ok=True)
            lib_path.write_text("library(test) { }\n")
    elif release == "v2":
        (root / "VERSION").write_text("ics55-v2\n")
        stdcell_root = root / "IP" / "STD_cell"
        for vt in ("SVT", "LVT", "HVT"):
            flavor_dir = stdcell_root / f"ICsprout55_SC9T_BASIC_{vt}"
            lef_path = flavor_dir / "lef" / f"ICsprout55_9T{vt}_basic.lef"
            lef_path.parent.mkdir(parents=True, exist_ok=True)
            lef_path.write_text("VERSION 5.8 ;\n")
    else:
        raise ValueError(f"unknown ICS55 release fixture: {release!r}")

    from chipcompiler.data.pdk import PDK_ICS55
    from chipcompiler.data.pdk.profiles import rcx_paths
    from chipcompiler.data.workspace.tool_configs import tool_config

    pdk = PDK_ICS55(root)
    paths = list(pdk.gds)
    if release == "v2":
        sta = tool_config(TEST_DIR.parent / "chipcompiler/tools/ecc/configs", "sta_ecc.json", pdk)
        for group in sta["liberty"]:
            for path in group["path"]:
                library = root / path.lstrip("/")
                library.parent.mkdir(parents=True, exist_ok=True)
                library.write_text("library(test) { }\n")
        paths.extend(root / path for path in rcx_paths(pdk))

    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    return root


@pytest.fixture
def minimal_ics55_pdk_factory():
    return create_minimal_ics55_pdk


@pytest.fixture
def edit_workspace(tmp_path, monkeypatch):
    from chipcompiler.engine import EngineFlow, create_workspace_from_spec
    from chipcompiler.engine.workspace.edit import worker

    fixture = TEST_DIR / "fixtures/workspace_spec"
    payload = json.loads((fixture / "valid.json").read_text())
    bindings = payload["workspaceBindings"]
    bindings["inputs"] = {k: str(fixture / v) for k, v in bindings["inputs"].items()}
    bindings["pdk"]["root"] = str(create_minimal_ics55_pdk(tmp_path / "pdk"))
    root = tmp_path / "workspace"
    workspace = create_workspace_from_spec(root, payload["workspaceSpec"], bindings)
    flow = EngineFlow(workspace)
    for row in workspace.flow.steps():
        row["state"] = "Success"
        if row["name"] in ("routing", "filler", "post_floorplan"):
            output = root / row["directory"] / "output"
            output.mkdir(parents=True, exist_ok=True)
            (output / f"gcd_{row['name']}.def.gz").write_bytes(gzip.compress(b"original"))
            (output / "geometry").mkdir()
            (output / "geometry/geometry.manifest").write_text("schema_version=2\n")
    assert flow.save()

    class Native:
        def init_config(self, *_args):
            return True

        def init_techlef(self, tech):
            return Path(tech).is_file()

        def init_lefs(self, lefs):
            return bool(lefs) and all(Path(path).is_file() for path in lefs)

        def read_def(self, source):
            self.design = gzip.decompress(Path(source).read_bytes())
            return True

        def layout_edit_inspect(self):
            return {"dbu_per_micron": 2000}

        def layout_edit_apply(self, patch, *, dry_run, geometry_schema_version):
            rejected = any(op.get("net") == "missing" for op in patch["ops"])
            if not dry_run and not rejected:
                self.design += b" edit"
            return {
                "ok": not rejected,
                "dry_run": dry_run,
                "summary": {},
                "applied_count": 0 if rejected else len(patch["ops"]),
                "modified_nets": [],
                "modified_special_nets": ["VDD"],
                "diagnostics": [
                    {"severity": "error", "code": "target_not_found", "message": "missing"}
                ]
                if rejected
                else [],
            }

        def def_save(self, path):
            path.write_bytes(gzip.compress(self.design))
            return True

        def geometry_snapshot_save(
            self, directory, *, schema_version, thumbnail_path, clock_tree_stage
        ):
            directory.mkdir()
            (directory / "geometry.manifest").write_bytes(
                f"schema_version={schema_version}\ndesign=".encode() + self.design
            )
            if thumbnail_path:
                thumbnail_path.write_bytes(self.design)
            return True

    monkeypatch.setattr(worker, "ECCToolsModule", Native)
    monkeypatch.setattr(worker, "run_worker", worker.execute)
    return root
