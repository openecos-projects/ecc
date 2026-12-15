import json
import tomllib

import tomli_w

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE


def _ready_project(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    project = tmp_path / "project"
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "VERSION").write_text("ics55-v2\n")
    assert cli_main.run(["init", str(project)]) == 0
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )
    return project, pdk


def test_project_apply_commits_config_and_manifest_together(tmp_path, monkeypatch):
    project, pdk = _ready_project(tmp_path, monkeypatch)
    timing_input = project / "fast.tcl"
    values = tomllib.loads(SDC_INPUT_TEMPLATE)
    values["primary_clocks"] = "create_clock -name CLK_clk -period 4 [get_ports clk]\n"
    timing_input.write_text(tomli_w.dumps(values))

    rc = cli_main.run(
        [
            "project",
            "apply",
            "--project",
            str(project),
            "--set",
            f"pdk.root={pdk}",
            "--set",
            "design.sdc=fast.tcl",
            "--set",
            "placement:place.target_density=0.7",
            "--add-rtl",
            "rtl/extra.v",
        ]
    )

    assert rc == 0
    config = (project / "ecc.toml").read_text()
    manifest = json.loads((project / "project.json").read_text())
    assert tomllib.loads(config)["design"]["sdc"] == "fast.tcl"
    params = tomllib.loads(config)["params"]
    assert params["step"] == {"placement": {"place": {"target_density": 0.7}}}
    assert manifest["base_design"]["pdk_root"] == str(pdk)
    assert manifest["base_design"]["frequency_mhz"] == 250.0


def test_project_apply_invalid_batch_changes_nothing(tmp_path, monkeypatch):
    project, pdk = _ready_project(tmp_path, monkeypatch)
    before_config = (project / "ecc.toml").read_text()
    before_manifest = (project / "project.json").read_text()

    rc = cli_main.run(
        [
            "project",
            "apply",
            "--project",
            str(project),
            "--set",
            f"pdk.root={pdk}",
            "--set",
            "placement:place.target_density=2.0",
        ]
    )

    assert rc == 1
    assert (project / "ecc.toml").read_text() == before_config
    assert (project / "project.json").read_text() == before_manifest


def test_project_reconcile_repairs_stale_base_design(tmp_path, monkeypatch):
    project, pdk = _ready_project(tmp_path, monkeypatch)
    text = (project / "ecc.toml").read_text().replace('root = ""', f'root = "{pdk}"')
    (project / "ecc.toml").write_text(text)

    assert cli_main.run(["project", "reconcile", "--project", str(project), "--no-wait"]) == 0

    manifest = json.loads((project / "project.json").read_text())
    assert manifest["base_design"]["pdk_root"] == str(pdk)


def test_project_reconcile_accepts_fresh_project_before_pdk_binding(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project)]) == 0

    assert cli_main.run(["project", "reconcile", "--project", str(project), "--no-wait"]) == 0

    manifest = json.loads((project / "project.json").read_text())
    assert manifest["workspaces"] == []
    assert manifest["base_design"].get("pdk_root", "") == ""


def test_project_apply_no_wait_returns_busy_without_changes(tmp_path, monkeypatch):
    from chipcompiler.project.manifest_write import manifest_lock

    project, _pdk = _ready_project(tmp_path, monkeypatch)
    before_config = (project / "ecc.toml").read_text()
    before_manifest = (project / "project.json").read_text()

    with manifest_lock(project):
        rc = cli_main.run(
            [
                "project",
                "apply",
                "--project",
                str(project),
                "--set",
                "design.frequency_mhz=250",
                "--no-wait",
            ]
        )

    assert rc == 20
    assert (project / "ecc.toml").read_text() == before_config
    assert (project / "project.json").read_text() == before_manifest


def test_project_apply_add_rtl_rejects_inline_design_table_cleanly(tmp_path, monkeypatch, capsys):
    project, _pdk = _ready_project(tmp_path, monkeypatch)
    toml_path = project / "ecc.toml"
    manifest_path = project / "project.json"
    toml_path.write_text(
        'design = { name = "gcd", top = "gcd", rtl = ["a.v"] }\n\n[pdk]\nname = "ics55"\n',
        encoding="utf-8",
    )
    before_toml = toml_path.read_bytes()
    before_manifest = manifest_path.read_bytes()
    capsys.readouterr()

    rc = cli_main.run(
        ["project", "apply", "--project", str(project), "--add-rtl", "b.v", "--plain"]
    )

    assert rc == 1
    out = capsys.readouterr().out
    assert "error=invalid_project_config" in out
    assert toml_path.read_bytes() == before_toml
    assert manifest_path.read_bytes() == before_manifest

    for bad_design in ("design = 1\n", '[[design]]\nname = "gcd"\n'):
        toml_path.write_text(bad_design + '[pdk]\nname = "ics55"\n', encoding="utf-8")
        assert (
            cli_main.run(
                ["project", "apply", "--project", str(project), "--add-rtl", "b.v", "--plain"]
            )
            == 1
        )
        assert "error=invalid_project_config" in capsys.readouterr().out
        assert (
            cli_main.run(
                ["project", "add", "design.rtl", "b.v", "--project", str(project), "--plain"]
            )
            == 1
        )
        assert "error=invalid_project_config" in capsys.readouterr().out


def test_project_apply_rejects_conflicting_or_duplicate_aliased_pdk_override_keys(tmp_path, capsys):
    project = tmp_path / "proj"
    assert cli_main.run(["init", str(project)]) == 0
    toml_path = project / "ecc.toml"
    manifest_path = project / "project.json"
    before_toml = toml_path.read_bytes()
    before_manifest = manifest_path.read_bytes()
    capsys.readouterr()

    for argv, expected_error in (
        (
            [
                "project",
                "apply",
                "--project",
                str(project),
                "--set",
                "pdk.overrides.tech=a.lef",
                "--unset",
                "pdk.tech",
                "--plain",
            ],
            "error=conflicting_project_patch",
        ),
        (
            [
                "project",
                "apply",
                "--project",
                str(project),
                "--set",
                "pdk.overrides.tech=a.lef",
                "--set",
                "pdk.tech=b.lef",
                "--plain",
            ],
            "error=duplicate_project_key",
        ),
        (
            [
                "project",
                "apply",
                "--project",
                str(project),
                "--unset",
                "pdk.overrides.tech",
                "--unset",
                "pdk.tech",
                "--plain",
            ],
            "error=conflicting_project_patch",
        ),
    ):
        assert cli_main.run(argv) == 1
        assert expected_error in capsys.readouterr().out
        assert toml_path.read_bytes() == before_toml
        assert manifest_path.read_bytes() == before_manifest

    # Unsetting a key declared via array-of-tables under an explicit parent table must fail.
    array_toml = (
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = ["rtl/gcd.v"]\nclock_port = "clk"\n\n'
        '[pdk]\nname = "ics55"\n\n[flow]\npreset = "rtl2gds"\n\n'
        '[params.macro]\n[[params.macro.placements]]\ninstance = "U1"\nx = 1\ny = 2\n'
        'orientation = "R0"\n'
    )
    toml_path.write_text(array_toml, encoding="utf-8")
    before_array_toml = toml_path.read_bytes()
    assert (
        cli_main.run(
            [
                "project",
                "apply",
                "--project",
                str(project),
                "--unset",
                "macro.placements",
                "--plain",
            ]
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "error=invalid_project_config" in out
    assert "key=macro.placements" in out
    assert "cannot safely remove params.macro.placements from non-assignment declaration" in out
    assert toml_path.read_bytes() == before_array_toml
