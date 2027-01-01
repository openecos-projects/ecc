"""Fresh projects and existing workspaces check the RCX inputs they actually use."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.inspection import env_probe
from chipcompiler.cli.project import run_preflight
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.cli.project.run_preflight import config_issues as real_config_issues
from chipcompiler.cli.project.run_preflight import pdk_issues as real_pdk_issues
from chipcompiler.cli.project.run_preflight import (
    pdk_issues_for_config as real_pdk_issues_for_config,
)
from chipcompiler.data.pdk import PDK_ICS55
from chipcompiler.data.workspace import Workspace, workspace_config_paths
from chipcompiler.data.workspace.layout import EccStep, YosysStep
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.diagnostics.findings import Checks
from chipcompiler.diagnostics.preflight import readiness


@pytest.fixture(autouse=True)
def real_preflight(monkeypatch, _stub_run_preflight):
    monkeypatch.setattr(run_preflight, "pdk_issues", real_pdk_issues)
    monkeypatch.setattr(run_preflight, "pdk_issues_for_config", real_pdk_issues_for_config)
    monkeypatch.setattr(run_preflight, "config_issues", real_config_issues)
    monkeypatch.setattr(
        env_probe,
        "static_probe",
        lambda component: env_probe.ProbeResult(component, env_probe.PASS),
    )


@pytest.fixture
def pdk_root(tmp_path, minimal_ics55_pdk_factory):
    root = minimal_ics55_pdk_factory(tmp_path / "pdk")
    layer_map = root / "techfile/icsprout55.layermap"
    layer_map.parent.mkdir(parents=True, exist_ok=True)
    layer_map.touch()
    return root


@pytest.fixture
def rcx_files(pdk_root):
    configs = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"
    profile = tool_config(configs, "rcx_ecc.json", PDK_ICS55(pdk_root))
    paths = [profile["mapping_file"]]
    for corner in profile["corners"]:
        paths.extend([corner["process_file"], corner["captab_file"]])
    # The local minimal PDK already supplies every RCX input. Install only this case’s subset.
    for path in paths:
        (pdk_root / path).unlink()
    return paths


@pytest.fixture
def project_dir(pdk_root, create_cli_project):
    return create_cli_project(pdk_root=pdk_root)


@pytest.fixture
def invoke(project_dir, capsys):
    def run(*args):
        capsys.readouterr()
        rc = cli_main.run([*args, "--project", project_dir, "--json"])
        return rc, json.loads(capsys.readouterr().out)

    return run


def _install(root, files):
    for relative in files:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


@pytest.mark.parametrize("preset", ["rtl2gds", "syn_sta"])
def test_ready_flow_checks_only_enabled_inputs(
    preset, project_dir, invoke, pdk_root, rcx_files, set_flow_preset
):
    if preset == "rtl2gds":
        _install(pdk_root, rcx_files)
    else:
        set_flow_preset(project_dir, preset)
    cfg = load_project_config(f"{project_dir}/ecc.toml")
    rc, records = invoke("pdk", "verify")
    assert (rc, records[1]["status"], records[1]["missing_files"]) == (0, "pass", [])
    assert invoke("check")[0] == 0
    assert env_probe.probe_pdk(cfg).status == env_probe.PASS
    assert run_preflight._preflight_environment(preset, project_dir, cfg=cfg) is None


@pytest.mark.parametrize("case", ["all", ".captab", ".itf", "wrong_path"])
def test_missing_inputs_block_all_fresh_checks(case, project_dir, invoke, pdk_root, rcx_files):
    if case == "all":
        missing = rcx_files
    elif case == "wrong_path":
        missing = [rcx_files[0]]
    else:
        missing = [next(path for path in reversed(rcx_files) if path.endswith(case))]
    _install(pdk_root, [path for path in rcx_files if path not in missing])
    misplaced: Path | None = None
    if case == "wrong_path":
        misplaced = Path("elsewhere") / Path(missing[0]).name
        _install(pdk_root, [misplaced])
        files, errors = run_preflight.missing_rcx_pdk_files(PDK_ICS55(pdk_root))
        assert not errors
        assert files == [
            {
                "role": "mapping_file",
                "path": str(pdk_root / missing[0]),
                "kind": "wrong_path",
                "found_at": [str(misplaced)],
            }
        ]

    rc, records = invoke("pdk", "verify")
    verify = records[1]
    assert (rc, verify["status"], verify["missing_files"]) == (1, "incomplete", missing)
    reason = verify["reason"]
    assert reason.count("pdk-rcx:") == len(missing)
    assert all(path in reason for path in missing)
    if case == "wrong_path":
        assert "wrong_path" in reason and str(misplaced) in reason
    else:
        assert "missing" in reason
    rc, records = invoke("check")
    assert (rc, records[0]["reason"]) == (1, reason)
    probe = env_probe.probe_pdk(load_project_config(f"{project_dir}/ecc.toml"))
    assert (probe.status, probe.remediation) == (env_probe.FAIL, reason)
    rc, records = invoke("run")
    assert (rc, records[0]["error"], records[0]["reason"]) == (1, "env_not_ready", reason)
    assert not Path(project_dir, "default").exists()
    assert all(not (pdk_root / path).exists() for path in missing)


def test_manifest_only_checks_rcx_from_env(
    project_dir, manifest_stubs, invoke, pdk_root, rcx_files, monkeypatch
):
    project = Path(project_dir)
    (project / "ecc.toml").unlink()
    entry = manifest_stubs.entry(project, "default")
    entry.update(start_step="synthesis", end_step="rcx")
    manifest_stubs.write(project, [entry])
    manifest = project / "project.json"
    document = json.loads(manifest.read_text())
    del document["base_design"]["pdk_root"]
    manifest.write_text(json.dumps(document))
    monkeypatch.setenv("ECC_PDK_ROOT", str(pdk_root))
    missing = next(path for path in rcx_files if path.endswith(".captab"))
    _install(pdk_root, [path for path in rcx_files if path != missing])

    rc, records = invoke("pdk", "verify")
    verify = records[1]
    assert (rc, verify["status"], verify["missing_files"]) == (1, "incomplete", [missing])
    assert "pdk-rcx:" in verify["reason"]
    rc, records = invoke("check")
    assert (rc, records[0]["reason"]) == (1, verify["reason"])


@pytest.mark.parametrize("end_step", ["rcx", "synthesis"])
def test_hybrid_manifest_scopes_rcx_checks(
    end_step, project_dir, manifest_stubs, invoke, pdk_root, rcx_files
):
    project = Path(project_dir)
    entry = manifest_stubs.entry(project, "default")
    entry.update(start_step="synthesis", end_step=end_step)
    manifest_stubs.write(project, [entry])
    toml = project / "ecc.toml"
    toml.write_text(toml.read_text().partition("[flow]")[0])
    missing = next(path for path in rcx_files if path.endswith(".captab"))
    _install(pdk_root, [path for path in rcx_files if path != missing])

    rc, records = invoke("pdk", "verify")
    verify = records[1]
    if end_step == "synthesis":
        assert (rc, verify["status"], verify["missing_files"]) == (0, "pass", [])
        assert invoke("check")[0] == 0
        return

    assert (rc, verify["status"], verify["missing_files"]) == (1, "incomplete", [missing])
    for command in ("check", "run"):
        rc, records = invoke(command)
        assert (rc, records[0]["reason"]) == (1, verify["reason"])
    # A standalone installation check includes all process files.
    rc, standalone = invoke("pdk", "verify", "--root", str(pdk_root), "--pdk", "ics55")
    assert (rc, standalone[1]["missing_files"]) == (1, [missing])
    rc = cli_main.run(["pdk", "set-root", str(pdk_root), "--project", project_dir, "--plain"])
    advisory = manifest_stubs.records()[1]
    assert (rc, advisory["status"], advisory["reason"]) == (0, "incomplete", verify["reason"])


@pytest.fixture
def workspace_flow(tmp_path, pdk_root):
    directory = tmp_path / "workspace"
    config = workspace_config_paths(directory)
    config["dir"].mkdir(parents=True)
    config["db"].write_text("{}")
    ws = Workspace(directory=directory, pdk=PDK_ICS55(pdk_root), config=config)
    return SimpleNamespace(workspace=ws, workspace_steps=[EccStep(name="rcx", tool="ecc")])


def test_workspace_uses_only_effective_inputs_without_writing(workspace_flow, pdk_root):
    ws = workspace_flow.workspace
    mapping = ws.directory / "custom.map"
    mapping.touch()
    (pdk_root / "custom.itf").touch()
    captab = pdk_root / "custom.captab"
    captab.touch()
    corner = {"process_file": "custom.itf", "captab_file": "custom.captab"}
    config = json.dumps({"mapping_file": str(mapping), "corners": [corner, corner]})
    ws.config["rcx"].write_text(config)

    result = run_preflight.build_run_preflight(workspace_flow, ["rcx"], only=None, force=False)
    assert result["ready"], result["issues"]
    checks = Checks()
    readiness(checks, workspace_flow.workspace_steps, ws.directory, ws=ws)
    assert checks.diagnostics == []
    assert ws.config["rcx"].read_text() == config

    captab.unlink()
    result = run_preflight.build_run_preflight(workspace_flow, ["rcx"], only=None, force=False)
    [issue] = result["issues"]
    assert (issue["component"], issue["kind"], issue["path"]) == ("pdk-rcx", "missing", str(captab))
    steps = [YosysStep(name="synthesis", tool="yosys"), *workspace_flow.workspace_steps]
    readiness(checks, steps, ws.directory, ws=ws)
    [diagnostic] = checks.diagnostics
    assert (diagnostic["code"], diagnostic.get("cause_step")) == ("pdk-rcx", "rcx")


@pytest.mark.parametrize("ledger_only", [False, True])
@pytest.mark.parametrize("contents", [None, "{", "[]"])
def test_bad_workspace_json_is_reported_only_as_config(workspace_flow, contents, ledger_only):
    if ledger_only:
        workspace_flow.workspace_steps = []
        workspace_flow.workspace.flow.data["steps"] = [{"name": "rcx", "tool": "ecc"}]
    path = workspace_flow.workspace.config["rcx"]
    if contents is not None:
        path.write_text(contents)
    result = run_preflight.build_run_preflight(workspace_flow, ["rcx"], only="rcx", force=True)
    assert result["ready"] is False
    [issue] = result["issues"]
    assert (issue["component"], issue["detail"]) == ("config", str(path))


@pytest.mark.parametrize(
    ("profile", "fields"),
    [
        ({}, ["mapping_file", "corners"]),
        ({"corners": []}, ["mapping_file", "corners"]),
        ({"corners": None}, ["mapping_file", "corners"]),
        ({"corners": [{"name": "slow"}]}, ["mapping_file", "process_file", "captab_file"]),
    ],
)
def test_incomplete_profile_names_each_missing_field(pdk_root, profile, fields):
    pdk = PDK_ICS55(pdk_root)
    pdk.version = ""  # Only the generic defaults and the PDK's own profile apply.
    path = pdk_root / "ecc-configs/ecc/rcx_ecc.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(profile))
    issues = run_preflight.pdk_issues(pdk, ["rcx"])
    assert [issue["component"] for issue in issues] == ["pdk-rcx"] * len(fields)
    for field, issue in zip(fields, issues, strict=True):
        assert field in issue["remediation"]
