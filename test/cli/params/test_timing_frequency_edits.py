"""Real CLI mutations keep synthesis metadata and scenario clocks consistent."""

import json
import tomllib

import pytest
import tomli_w

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.timing_template import SDC_INPUT_FILENAME
from chipcompiler.data import create_workspace, load_workspace, refresh_workspace_config
from chipcompiler.data.parameter import save_parameter
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts


@pytest.fixture
def fresh_timing_project(tmp_path, minimal_ics55_pdk_factory):
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project), "--design-name", "gcd"]) == 0
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    (project / "gcd.v").write_text("module gcd(input clk); endmodule\n")
    assert cli_main.run(["project", "set", "design.rtl", "gcd.v", "--project", str(project)]) == 0
    config = project / "ecc.toml"
    document = tomllib.loads(config.read_text())
    document["pdk"]["root"] = str(pdk)
    config.write_text(tomli_w.dumps(document))
    return project


@pytest.fixture
def timing_project(fresh_timing_project):
    project = fresh_timing_project
    assert cli_main.run(["workspace", "create", "default", "--project", str(project)]) == 0
    workspace = load_workspace(project / "default")
    generate_timing_scripts(workspace, has_io_cells=False)
    return project


@pytest.mark.parametrize(
    ("command", "override"),
    [
        (["workspace", "create", "ws"], ["--set", "design.frequency_mhz=145"]),
        (["run", "--workspace", "ws"], ["--set", "design.frequency_mhz=145"]),
        (["workspace", "create", "ws"], []),
    ],
    ids=["create-cli", "run-cli", "create-toml"],
)
def test_conflicting_frequency_rejects_fresh_workspace(
    fresh_timing_project, capsys, command, override
):
    project = fresh_timing_project
    if not override:
        config = project / "ecc.toml"
        document = tomllib.loads(config.read_text())
        document.setdefault("params", {}).setdefault("design", {})["frequency_mhz"] = 145
        config.write_text(tomli_w.dumps(document))
    capsys.readouterr()

    assert cli_main.run([*command, *override, "--project", str(project)]) == 1

    output = capsys.readouterr().out
    assert "design.frequency_mhz is fixed at 100 MHz by primary_clocks" in output
    assert "design.sdc" in output
    assert not (project / "ws").exists()
    manifest = json.loads((project / "project.json").read_text())
    assert "ws" not in [entry["workspace_id"] for entry in manifest["workspaces"]]


def test_matching_frequency_creates_fresh_workspace(fresh_timing_project):
    project = fresh_timing_project
    assert (
        cli_main.run(
            [
                "workspace",
                "create",
                "ws",
                "--set",
                "design.frequency_mhz=100",
                "--project",
                str(project),
            ]
        )
        == 0
    )

    data = load_workspace(project / "ws").parameters.data
    assert (
        data["frequency_max"]
        == SdcInputs.from_parameters(data).primary_clock().frequency_mhz
        == 100
    )
    assert data["_param_sources"]["design.frequency_mhz"] == "cli"


def test_create_workspace_rejects_conflicting_explicit_frequency(fresh_timing_project):
    project = fresh_timing_project
    pdk = tomllib.loads((project / "ecc.toml").read_text())["pdk"]
    directory = project / "ws"
    with pytest.raises(ValueError, match="primary_clocks"):
        create_workspace(
            directory=directory,
            origin_def="",
            origin_verilog=project / "gcd.v",
            pdk=pdk["name"],
            pdk_root=pdk["root"],
            parameters={
                "design": "gcd",
                "top_module": "gcd",
                "_explicit_frequency": True,
                "frequency_max": 145,
            },
            sdc=project / SDC_INPUT_FILENAME,
        )
    assert not directory.exists()


def _files(directory):
    """Capture persisted workspace state, excluding diagnostic logs."""
    return {
        path.relative_to(directory): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file() and path.relative_to(directory).parts[0] != "log"
    }


@pytest.mark.parametrize(
    "command",
    [
        ["set", "design.frequency_mhz", "200"],
        ["apply", "--set", "flow.run_analysis=false", "--set", "design.frequency_mhz=200"],
    ],
    ids=["single", "batch"],
)
def test_conflicting_frequency_edit_preserves_workspace_state(timing_project, command, capsys):
    project = timing_project
    directory = project / "default"
    before = _files(directory)
    inputs = SdcInputs.from_file(project / SDC_INPUT_FILENAME)
    # The workspace owns its frozen input, regardless of later project edits.
    (project / SDC_INPUT_FILENAME).write_text("no longer valid\n")
    capsys.readouterr()

    assert (
        cli_main.run(["param", *command, "--workspace", "default", "--project", str(project)]) == 1
    )

    output = capsys.readouterr().out
    assert "primary_clocks" in output
    assert "new workspace" in output
    assert _files(directory) == before
    loaded = load_workspace(directory)
    assert {key: loaded.parameters.data[key] for key in inputs.parameters()} == inputs.parameters()
    refresh_workspace_config(loaded)
    generate_timing_scripts(loaded, has_io_cells=False)
    assert _files(directory / "origin") == {
        path.relative_to("origin"): content
        for path, content in before.items()
        if path.parts[0] == "origin"
    }


@pytest.mark.parametrize("legacy", [False, True], ids=["literal", "legacy"])
def test_compatible_frequency_edits_keep_metadata_and_scenario_clocks_aligned(
    timing_project, legacy
):
    project = timing_project
    workspace = load_workspace(project / "default")
    original = SdcInputs.from_parameters(workspace.parameters.data)
    frequency = original.primary_clock().frequency_mhz
    if legacy:
        workspace.parameters.data["sdc"] = {
            "clock_list": "clk MAX:100 WCL:100 MIN:100 ML:100 TYP:100\n"
        }
        assert save_parameter(workspace.parameters)
        frequency = 200.0

    assert (
        cli_main.run(
            [
                "param",
                "set",
                "design.frequency_mhz",
                str(frequency),
                "--workspace",
                "default",
                "--project",
                str(project),
            ]
        )
        == 0
    )

    loaded = load_workspace(workspace.directory)
    refresh_workspace_config(loaded)
    generate_timing_scripts(loaded, has_io_cells=False)
    inputs = SdcInputs.from_parameters(loaded.parameters.data)
    assert (
        loaded.parameters.data["frequency_max"],
        inputs.clocks(loaded.parameters.data, "TYP")[0].frequency_mhz,
    ) == (frequency, frequency)
    for path in (loaded.directory / "origin").glob("*CTS/*.tcl"):
        if legacy:
            assert f"set clk_freq_mhz {frequency}" in path.read_text()
            assert f'lappend timing_clock_periods "CLK_clk" {1000 / frequency}' in path.read_text()
        else:
            assert original.primary_clocks in path.read_text()


def test_project_param_set_and_apply_warn_when_timing_input_shadows_frequency(
    timing_project, capsys, plain_records
):
    project = timing_project
    capsys.readouterr()

    rc = cli_main.run(
        ["param", "set", "design.frequency_mhz", "250", "--project", str(project), "--plain"]
    )
    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    assert [record.get("warning") for record in records] == ["timing_inputs_override_design", None]
    assert records[1]["status"] == "set"

    rc = cli_main.run(
        [
            "param",
            "apply",
            "--set",
            "design.frequency_mhz=300",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    assert [record.get("warning") for record in records] == ["timing_inputs_override_design", None]
    assert records[1]["status"] == "applied"

    rc = cli_main.run(["param", "set", "design.frequency_mhz", "275", "--project", str(project)])
    assert rc == 0
    text_out = capsys.readouterr().out
    assert "warning (timing_inputs_override_design):" in text_out
    assert "set design.frequency_mhz = 275.0 (ecc.toml)" in text_out


def test_fresh_workspace_create_rejects_conflicting_frequency_override_against_timing_input(
    timing_project, capsys, plain_records
):
    project = timing_project
    capsys.readouterr()

    rc = cli_main.run(
        [
            "workspace",
            "create",
            "conflict_ws",
            "--set",
            "design.frequency_mhz=200",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 1
    records = plain_records(capsys.readouterr().out)
    assert records[0]["kind"] == "error"
    assert "primary_clocks" in records[0]["reason"]
    assert not (project / "conflict_ws").exists()

    rc = cli_main.run(
        [
            "workspace",
            "create",
            "matching_ws",
            "--set",
            "design.frequency_mhz=100",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 0
    assert (project / "matching_ws").is_dir()

    # Also applies when design.sdc is unset and timing comes from --set pdk.sdc=...
    assert cli_main.run(["project", "unset", "design.sdc", "--project", str(project)]) == 0
    capsys.readouterr()
    rc = cli_main.run(
        [
            "workspace",
            "create",
            "pdk_sdc_conflict",
            "--set",
            f"pdk.sdc={SDC_INPUT_FILENAME}",
            "--set",
            "design.frequency_mhz=200",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 1
    records = plain_records(capsys.readouterr().out)
    assert "primary_clocks" in records[0]["reason"]
    assert not (project / "pdk_sdc_conflict").exists()

    # [params.pdk] sdc = "clock.toml" and [pdk.overrides] sdc = "clock.toml" both govern
    # fresh creation and warn on shadowed project frequency edits.
    clock_toml = project / "clock.toml"
    clock_toml.write_text((project / SDC_INPUT_FILENAME).read_text(encoding="utf-8"))
    config_path = project / "ecc.toml"
    base_toml = config_path.read_text(encoding="utf-8")
    for section in ("[params.pdk]", "[pdk.overrides]"):
        config_path.write_text(f'{base_toml}\n{section}\nsdc = "clock.toml"\n', encoding="utf-8")
        capsys.readouterr()
        rc = cli_main.run(
            [
                "workspace",
                "create",
                f"ws_{section.strip('[]').replace('.', '_')}",
                "--set",
                "design.frequency_mhz=200",
                "--project",
                str(project),
                "--plain",
            ]
        )
        assert rc == 1
        assert "primary_clocks" in plain_records(capsys.readouterr().out)[0]["reason"]

        rc = cli_main.run(
            ["param", "set", "design.frequency_mhz", "250", "--project", str(project), "--plain"]
        )
        assert rc == 0
        set_records = plain_records(capsys.readouterr().out)
        assert set_records[0]["warning"] == "timing_inputs_override_design"
        assert set_records[0]["timing_input"] == "clock.toml"
        assert "clock.toml" in set_records[0]["reason"]

        rc = cli_main.run(
            [
                "param",
                "apply",
                "--set",
                "design.frequency_mhz=275",
                "--project",
                str(project),
                "--plain",
            ]
        )
        assert rc == 0
        apply_records = plain_records(capsys.readouterr().out)
        assert apply_records[0]["warning"] == "timing_inputs_override_design"
        assert apply_records[0]["timing_input"] == "clock.toml"

    # Explicit empty --set pdk.sdc= stops fallback to [params.pdk] sdc = "clock.toml"
    # through preflight AND workspace creation, letting --set design.frequency_mhz=200 apply.
    from chipcompiler.data.workspace.sdc import _GENERATED_MARKER

    config_path.write_text(f'{base_toml}\n[params.pdk]\nsdc = "clock.toml"\n', encoding="utf-8")
    capsys.readouterr()
    rc = cli_main.run(
        [
            "workspace",
            "create",
            "ws_clear_pdk_sdc",
            "--set",
            "pdk.sdc=",
            "--set",
            "design.frequency_mhz=200",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 0, capsys.readouterr().out
    assert load_workspace(project / "ws_clear_pdk_sdc").parameters.data["frequency_max"] == 200.0

    # ECC-generated SDC pointed to by pdk.sdc is skipped by workspace creation and preflight.
    generated_sdc = project / "generated.sdc"
    generated_sdc.write_text(
        f"{_GENERATED_MARKER}\ncreate_clock -name clk -period 10 [get_ports clk]\n",
        encoding="utf-8",
    )
    config_path.write_text(f'{base_toml}\n[params.pdk]\nsdc = "generated.sdc"\n', encoding="utf-8")
    capsys.readouterr()
    rc = cli_main.run(
        [
            "workspace",
            "create",
            "ws_generated_sdc",
            "--set",
            "design.frequency_mhz=200",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 0
    assert (project / "ws_generated_sdc").is_dir()
    capsys.readouterr()
    rc = cli_main.run(
        ["param", "set", "design.frequency_mhz", "250", "--project", str(project), "--plain"]
    )
    assert rc == 0
    assert [record.get("warning") for record in plain_records(capsys.readouterr().out)] == [None]


def test_fork_and_refresh_preserve_frozen_filelist(fresh_timing_project):
    from chipcompiler.data.workspace.layout import YosysStep
    from chipcompiler.tools.yosys.builder import synthesis_rtl

    project = fresh_timing_project
    rtl = project / "rtl"
    rtl.mkdir()
    (project / "gcd.v").rename(rtl / "gcd.v")
    (rtl / "include").mkdir()
    (rtl / "include" / "defs.vh").write_text("`define WIDTH 8\n")
    (project / "filelist.f").write_text("+incdir+rtl/include\nrtl/gcd.v\n")
    args = ["--project", str(project)]
    assert cli_main.run(["project", "set", "design.rtl", "filelist.f", *args]) == 0
    assert cli_main.run(["workspace", "create", "base", *args]) == 0
    clock = project / SDC_INPUT_FILENAME
    clock.write_text(clock.read_text().replace("-period 10", "-period 5"))
    assert cli_main.run(["workspace", "fork", "base", "forked", "--from", "synthesis", *args]) == 0

    target = project / "forked"
    for refresh in (False, True):
        if refresh:
            assert cli_main.run(["workspace", "refresh", "forked", *args]) == 0
        workspace = load_workspace(target)
        assert workspace.parameters.data["file_list"] == "origin/filelist.f"
        assert workspace.parameters.data["frequency_max"] == (200 if refresh else 100)
        assert synthesis_rtl(workspace, YosysStep()) == target / "origin/filelist.f"
        assert _files(target / "origin/rtl") == _files(rtl)

    before = _files(target)
    (rtl / "gcd.v").unlink()
    assert cli_main.run(["workspace", "refresh", "forked", *args]) != 0
    assert _files(target) == before
    (target / "origin/rtl/gcd.v").unlink()
    assert (
        cli_main.run(["workspace", "fork", "forked", "broken", "--from", "synthesis", *args]) != 0
    )
    assert not (project / "broken").exists()


def test_refresh_combines_rtl_and_relative_filelist(fresh_timing_project):
    from chipcompiler.utility.filelist import parse_filelist_content, parse_incdir_content

    project = fresh_timing_project
    args = ["--project", str(project)]
    assert cli_main.run(["workspace", "create", "base", *args]) == 0
    rtl = project / "sub"
    (rtl / "include").mkdir(parents=True)
    (rtl / "include/defs.vh").write_text("`define WIDTH 8\n")
    (rtl / "mem.v").write_text("module mem(); endmodule\n")
    (rtl / "files.f").write_text("+incdir+include\nmem.v\n")
    assert cli_main.run(["project", "add", "design.rtl", "sub/files.f", *args]) == 0
    assert cli_main.run(["workspace", "refresh", "base", *args]) == 0
    target = project / "base"
    workspace = load_workspace(target)
    frozen = target / workspace.parameters.data["file_list"]
    text = frozen.read_text()
    assert [(frozen.parent / item).read_text() for item in parse_filelist_content(text)] == [
        (project / "gcd.v").read_text(),
        (rtl / "mem.v").read_text(),
    ]
    (incdir,) = parse_incdir_content(text)
    assert _files(frozen.parent / incdir) == _files(rtl / "include")
    before = _files(target)
    (rtl / "include").rename(rtl / "missing")
    assert cli_main.run(["workspace", "refresh", "base", *args]) != 0
    assert _files(target) == before
