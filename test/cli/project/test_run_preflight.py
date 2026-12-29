import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli.project import run_preflight as run_preflight_module
from chipcompiler.cli.project.run_preflight import (
    build_run_preflight,
    output_paths,
    pdk_issues_for_config,
    preflight_failure,
)
from chipcompiler.cli.project.run_preflight import (
    config_issues as real_config_issues,
)
from chipcompiler.cli.project.run_preflight import (
    pdk_issues as real_pdk_issues,
)
from chipcompiler.data.workspace.layout import OutputPaths, StepInput


@pytest.fixture(autouse=True)
def _use_real_resource_preflight(monkeypatch, _stub_run_preflight):
    """Exercise resource checks here; the shared CLI fixture isolates them."""
    monkeypatch.setattr(run_preflight_module, "pdk_issues", real_pdk_issues)
    monkeypatch.setattr(run_preflight_module, "config_issues", real_config_issues)


def test_build_run_preflight_reports_missing_inputs(tmp_path):
    existing = tmp_path / "input.v"
    existing.write_text("module top; endmodule\n")
    missing = tmp_path / "missing.def"
    flow = SimpleNamespace(
        workspace_steps=[
            SimpleNamespace(
                name="placement",
                tool="ecc",
                input=StepInput(verilog=existing, def_=missing),
                output=OutputPaths(),
            )
        ]
    )

    result = build_run_preflight(flow, ["placement"], only="placement", force=False)

    assert result["ready"] is False
    assert result["selected_steps"][0]["tool"] == "ecc"
    assert result["missing_inputs"] == [{"step": "placement", "input": "def", "path": str(missing)}]


def test_output_paths_serializes_declared_paths(tmp_path):
    output = tmp_path / "out.v"
    flow = SimpleNamespace(
        workspace_steps=[
            SimpleNamespace(
                name="synthesis",
                output=OutputPaths(verilog=output, db=None),
            )
        ]
    )

    assert output_paths(flow, ["synthesis"]) == {"synthesis": [str(output)]}


def test_build_run_preflight_checks_tools_pdk_and_config(tmp_path, monkeypatch):
    from chipcompiler.cli.inspection.env_probe import FAIL, ProbeResult

    workspace = SimpleNamespace(
        directory=tmp_path / "workspace",
        config={},
        pdk=SimpleNamespace(
            root=tmp_path / "pdk",
            mapping_file=None,
            sdc=None,
            validate=lambda: None,
            description={},
        ),
    )
    flow = SimpleNamespace(
        workspace=workspace,
        workspace_steps=[
            SimpleNamespace(
                name="filler",
                tool="ecc",
                input=StepInput(),
                output=OutputPaths(),
            )
        ],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.inspection.env_probe.probe_environment",
        lambda components: [ProbeResult("ecc-tools", FAIL, remediation="install ECC")],
    )

    result = build_run_preflight(flow, ["filler"], only=None, force=False)

    assert result["ready"] is False
    assert [issue["component"] for issue in result["tool_issues"]] == ["ecc-tools"]
    assert [issue["component"] for issue in result["pdk_issues"]] == ["pdk-layermap"]
    assert {issue["detail"] for issue in result["config_issues"]} == {
        str(tmp_path / "workspace" / "config" / "db_ecc.json"),
        str(tmp_path / "workspace" / "config" / "filler_ecc.json"),
    }
    assert preflight_failure(result) == {
        "error": "env_not_ready",
        "reason": (
            "ecc-tools: install ECC; "
            "pdk-layermap: Set pdk.overrides.mapping_file to the PDK GDS layer map "
            "(for example techfile/icsprout55.layermap).; "
            "config: Restore the workspace configuration file or recreate the workspace.; "
            "config: Restore the workspace configuration file or recreate the workspace."
        ),
    }


def test_build_run_preflight_accepts_present_pdk_and_config_resources(tmp_path, monkeypatch):
    config_dir = tmp_path / "workspace" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "db_ecc.json").write_text("{}")
    (config_dir / "filler_ecc.json").write_text("{}")
    mapping_file = tmp_path / "pdk" / "icsprout55.layermap"
    mapping_file.parent.mkdir()
    mapping_file.write_text("layermap")

    flow = SimpleNamespace(
        workspace=SimpleNamespace(
            directory=tmp_path / "workspace",
            config={},
            pdk=SimpleNamespace(
                root=tmp_path / "pdk",
                mapping_file=mapping_file,
                sdc=None,
                validate=lambda: None,
                description={},
            ),
        ),
        workspace_steps=[
            SimpleNamespace(
                name="filler",
                tool="ecc",
                input=StepInput(),
                output=OutputPaths(),
            )
        ],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.inspection.env_probe.probe_environment",
        lambda components: [],
    )

    result = build_run_preflight(flow, ["filler"], only=None, force=False)

    assert result["ready"] is True
    assert result["issues"] == []


def test_fresh_target_pdk_preflight_does_not_require_generated_sdc(tmp_path, monkeypatch):
    pdk = SimpleNamespace(
        root=tmp_path / "pdk",
        mapping_file=tmp_path / "pdk" / "icsprout55.layermap",
        sdc=None,
        validate=lambda: None,
        description={},
    )
    pdk.mapping_file.parent.mkdir()
    pdk.mapping_file.write_text("layermap")
    monkeypatch.setattr(
        "chipcompiler.cli.project.config.resolve_pdk_root",
        lambda cfg: str(tmp_path / "pdk"),
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.config.resolve_pdk_overrides",
        lambda cfg: {},
    )
    monkeypatch.setattr("chipcompiler.data.pdk.get_pdk", lambda *args, **kwargs: pdk)

    from chipcompiler.cli.project.config import ProjectConfig

    issues = pdk_issues_for_config(ProjectConfig(pdk_name="ics55"), ["filler", "sta"])

    assert issues == []


def test_fresh_run_requires_emir_technology_before_execution(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, capsys, monkeypatch
):
    from chipcompiler.cli import main as cli_main

    project = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"))
    monkeypatch.setattr("chipcompiler.engine.execute", lambda *a, **kw: pytest.fail("ran tools"))
    args = ["--project", project, "--json"]
    capsys.readouterr()
    assert cli_main.run(["run", *args]) == 1
    error = json.loads(capsys.readouterr().out)[0]
    assert "ecc param set emir.technology_file_path" in error["reason"]
    assert not Path(error["workspace"]).exists()

    # A workspace can be prepared first and configured before running. A failed
    # overwrite must also leave that workspace available for the correction.
    assert cli_main.run(["workspace", "create", "first", *args]) == 0
    workspace = Path(json.loads(capsys.readouterr().out)[0]["workspace"])
    ledger = workspace / "home/flow.json"
    original = ledger.read_bytes()
    assert cli_main.run(["run", "--workspace", "first", "--overwrite", *args]) == 1
    assert "emir.technology_file_path" in capsys.readouterr().out
    assert ledger.read_bytes() == original


@pytest.mark.parametrize("legacy", [False, True])
def test_config_preflight_reports_missing_emir_technology_file(tmp_path, legacy):
    config_dir = tmp_path / "workspace" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "db_ecc.json").write_text("{}")
    emir_config = config_dir / "emir_ecc.json"
    if legacy:
        # An imported workspace may retain the original absolute path.
        test_file = tmp_path / "original" / "config" / "ics55_synthetic.tech"
        test_file.parent.mkdir(parents=True)
        test_file.touch()
        emir_config.write_text(json.dumps({"technology_file_path": str(test_file)}))
        reason = "EMIR still points to the legacy workspace test file."
    else:
        emir_config.write_text("{}")
        reason = "EMIR technology file is unset."
    workspace = SimpleNamespace(
        directory=tmp_path / "workspace",
        config={"emir": emir_config},
    )
    emir_step = SimpleNamespace(name="emir", tool="ecc")

    assert real_config_issues(workspace, [SimpleNamespace(name="synthesis", tool="yosys")]) == []
    issues = real_config_issues(workspace, [emir_step])

    assert issues == [
        {
            "component": "config-emir",
            "status": "fail",
            "required": True,
            "detail": str(emir_config),
            "remediation": (
                f"{reason} Run `ecc param set emir.technology_file_path /path/to/process.tech` "
                "and add `--workspace NAME` for an existing workspace."
            ),
        }
    ]


def test_config_preflight_rejects_external_source_mode_without_emir_ploc(tmp_path):
    config_dir = tmp_path / "workspace" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "db_ecc.json").write_text("{}")
    (config_dir / "routing_ecc.json").write_text("{}")
    (config_dir / "macro_location.tcl").write_text("")
    tech_file = tmp_path / "process.tech"
    tech_file.write_text("METAL MET4\n")
    floorplan_config = config_dir / "floorplan_ecc.json"
    floorplan_config.write_text('{"pdn_generator": {"source_mode": "external"}}')
    emir_config = config_dir / "emir_ecc.json"
    emir_config.write_text(f'{{"technology_file_path": "{tech_file}", "ploc_file_path": ""}}')
    workspace = SimpleNamespace(
        directory=tmp_path / "workspace",
        config={"floorplan": floorplan_config, "emir": emir_config},
    )
    steps = [
        SimpleNamespace(name="post_floorplan", tool="ecc"),
        SimpleNamespace(name="emir", tool="ecc"),
    ]

    issues = real_config_issues(workspace, steps)
    assert len(issues) == 1
    assert issues[0]["component"] == "config-emir"
    assert "source_mode is 'external'" in issues[0]["remediation"]

    ploc_file = tmp_path / "ext.ploc"
    ploc_file.write_text("VDD 10 10 MET4\n")
    emir_config.write_text(
        f'{{"technology_file_path": "{tech_file}", "ploc_file_path": "{ploc_file}"}}'
    )
    assert real_config_issues(workspace, steps) == []


def test_config_preflight_accepts_dreamplace_steps_before_their_step_configs_exist(tmp_path):
    from pathlib import Path

    from chipcompiler.data import PDK, OriginDesign, Workspace
    from chipcompiler.data.parameter import get_parameters
    from chipcompiler.data.workspace import init_workspace_config

    workspace = Workspace(
        directory=tmp_path / "workspace",
        design=OriginDesign(name="gcd"),
        pdk=PDK(tech=Path("tech.lef"), lefs=[Path("std.lef")]),
        parameters=get_parameters("ics55"),
    )
    init_workspace_config(workspace)
    steps = [
        SimpleNamespace(name=name, tool=tool)
        for name, tool in (
            ("macro_placement", "ecc"),
            ("placement", "dreamplace"),
            ("diff_opt", "dreamplace"),
            ("diff_sizing", "dreamplace"),
            ("legalization", "dreamplace"),
            ("timing_optimization", "sizer"),
        )
    ]

    issues = real_config_issues(workspace, steps)

    assert (issues, sorted(workspace.directory.glob("*/config/dreamplace_ecc.json"))) == ([], [])


@pytest.mark.parametrize("step", ["harden", "drc", "lvs", "antenna_check"])
def test_preflight_requires_gds_for_layout_consumers(tmp_path, step):
    from chipcompiler.data.pdk import PDK

    view = tmp_path / "cells"
    view.touch()
    pdk = PDK(root=tmp_path, tech=view, lefs=[view], libs=[view], sdc=view, mapping_file=view)
    assert real_pdk_issues(pdk, ["synthesis"]) == []
    assert [issue["component"] for issue in real_pdk_issues(pdk, [step])] == ["pdk-gds"]
    pdk.gds = [view]
    assert real_pdk_issues(pdk, [step]) == []


def test_macro_gds_check_is_advisory_and_limited_to_streamout(tmp_path):
    from chipcompiler.data.pdk import PDK

    lef = tmp_path / "blocks.lef"
    lef.write_text("MACRO RAM\n CLASS BLOCK ;\nEND RAM\n")
    pdk = PDK(lefs=[lef])
    assert run_preflight_module.streamout_warnings(pdk, ["synthesis", "sta"]) == []
    for step in ("filler", "harden"):
        (warning,) = run_preflight_module.streamout_warnings(pdk, [step])
        assert warning["masters"] == ["RAM"]
        assert warning["warning"] == "missing_macro_gds"

    bad_gds = tmp_path / "broken.gds"
    bad_gds.write_bytes(b"corrupt layout")
    pdk.gds = [bad_gds]
    (warning,) = run_preflight_module.streamout_warnings(pdk, ["filler"])
    assert warning["warning"] == "macro_gds_unverified"


def test_macro_gds_warning_accepts_matching_sibling_and_rejects_wrong_name(tmp_path):
    db = pytest.importorskip("klayout.db")

    from chipcompiler.cli.project.readiness import macro_gds_warnings

    lef = tmp_path / "ram_harden.lef"
    lef.write_text("MACRO RAM\n CLASS BLOCK ;\nEND RAM\n")
    base = tmp_path / "std.gds"
    base_layout = db.Layout()
    base_layout.create_cell("INV")
    base_layout.write(str(base))

    sibling = lef.with_suffix(".gds")
    wrong = db.Layout()
    wrong.create_cell("OTHER").shapes(wrong.layer(2, 1)).insert(db.Box(0, 0, 100, 100))
    wrong.write(str(sibling))
    (warning,) = macro_gds_warnings([lef], [base])
    assert warning["warning"] == "missing_macro_gds"
    assert warning["masters"] == ["RAM"]

    right = db.Layout()
    right.create_cell("RAM").shapes(right.layer(2, 1)).insert(db.Box(0, 0, 100, 100))
    right.write(str(sibling))
    assert macro_gds_warnings([lef], [base]) == []


def test_preflight_carries_selected_missing_pdk_tier(tmp_path, minimal_ics55_pdk_factory):
    from chipcompiler.cli.project.config import ProjectConfig
    from chipcompiler.data.pdk.profiles import liberty_path

    root = minimal_ics55_pdk_factory(tmp_path / "pdk")
    path = liberty_path("LVT", "ss_v0p9_125c")
    config = ProjectConfig(
        pdk_name="ics55",
        pdk_root=str(root),
        params_overrides={
            "sta.liberty": [{"corner": "LOW", "temperature": 125, "path": [f"/{path}"]}],
            "sta.signoff": [{"LOW": ["Cworst"]}],
        },
    )
    assert pdk_issues_for_config(config, ["synthesis"]) == []
    issues = pdk_issues_for_config(config, ["sta"])
    assert len(issues) == 1
    assert issues[0]["missing_pdk_tier"] == "ics55-9t-nldm-extra"
    assert issues[0]["missing_files"] == [str(path)]
    assert issues[0]["install_hint"] == "ecosup pdk add extra"
