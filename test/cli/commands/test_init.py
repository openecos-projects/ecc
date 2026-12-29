import errno
import json
import tomllib
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project import project_init
from chipcompiler.cli.project.timing_template import SDC_INPUT_FILENAME, SDC_INPUT_TEMPLATE


def test_init_gcd_example_passes_check(tmp_path, minimal_ics55_pdk_factory, monkeypatch, capsys):
    project = tmp_path / "first-project"
    root = minimal_ics55_pdk_factory(tmp_path / "test-pdk")
    monkeypatch.setenv("ECC_PDK_ROOT", str(root))

    assert cli_main.run(["init", str(project), "--example", "gcd"]) == 0

    source = Path(__file__).resolve().parents[3] / "docs/examples/gcd/gcd.v"
    assert (project / "rtl/gcd.v").read_bytes() == source.read_bytes()
    config = tomllib.loads((project / "ecc.toml").read_text())
    assert config["design"] == {
        "name": "first-project",
        "top": "gcd",
        "rtl": ["rtl/gcd.v"],
        "clock_port": "clk",
        "frequency_mhz": 100.0,
        "sdc": SDC_INPUT_FILENAME,
    }
    capsys.readouterr()
    monkeypatch.chdir(project / "rtl")
    assert cli_main.run(["check", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert [(row.get("check"), row["status"]) for row in records[:2]] == [
        (None, "checked"),
        ("rtl", "pass"),
    ]


def test_init_rejects_unknown_example(tmp_path, capsys, plain_records):
    project = tmp_path / "missing-parent" / "first-project"

    assert cli_main.run(["init", str(project), "--example", "unknown", "--plain"]) == 1

    record = plain_records(capsys.readouterr().out)[0]
    assert record["error"] == "unknown_example"
    assert "Supported examples: gcd" in record["reason"]
    assert not project.parent.exists()


class TestInit:
    def test_init_falls_back_when_filesystem_rejects_renameat2_flags(self, tmp_path, monkeypatch):
        def unsupported_renameat2(source, target, flags):
            raise OSError(errno.EINVAL, "Invalid argument", target)

        monkeypatch.setattr(project_init, "_renameat2", unsupported_renameat2)
        selected = tmp_path / "selected"
        selected.mkdir(mode=0o750)

        assert cli_main.run(["init", str(selected), "--design-name", "gcd"]) == 0
        assert (selected / "project.json").is_file()
        assert (selected / "ecc.toml").is_file()
        assert selected.stat().st_mode & 0o777 == 0o750

    def test_init_creates_skeleton(self, tmp_path):
        project_path = str(tmp_path / "gcd")
        rc = cli_main.run(["init", project_path])
        assert rc == 0

        assert (tmp_path / "gcd" / "ecc.toml").exists()
        assert {entry.name for entry in (tmp_path / "gcd").iterdir()} == {
            "ecc.toml",
            "project.json",
            SDC_INPUT_FILENAME,
        }
        timing = tmp_path / "gcd" / SDC_INPUT_FILENAME
        assert timing.read_text() == SDC_INPUT_TEMPLATE
        config = tomllib.loads((tmp_path / "gcd" / "ecc.toml").read_text())
        assert config["design"] == {
            "name": "gcd",
            "top": "gcd",
            "rtl": [],
            "sdc": SDC_INPUT_FILENAME,
        }
        manifest = json.loads((tmp_path / "gcd" / "project.json").read_text())
        assert manifest["schema_version"] == 1
        assert manifest["workspaces"] == []
        assert manifest["root_path"] == str(tmp_path / "gcd")
        assert manifest["base_design"]["sdc"] == config["design"]["sdc"]
        assert manifest["base_design"]["rtl_list"] == config["design"]["rtl"]
        assert manifest["base_design"].get("origin_verilog", "") == ""
        assert not (tmp_path / "gcd" / "runs").exists()

    def test_init_output_has_disclosure_commands(self, tmp_path, capsys):
        project_path = str(tmp_path / "myproj")
        rc = cli_main.run(["init", project_path])
        assert rc == 0
        out = capsys.readouterr().out
        assert "ecc check" in out
        assert "ecc run" in out

    def test_init_fails_if_ecc_toml_exists(self, tmp_path):
        project_dir = tmp_path / "gcd"
        project_dir.mkdir()
        (project_dir / "ecc.toml").write_text("[design]\n")
        rc = cli_main.run(["init", str(project_dir)])
        assert rc == 1

    def test_init_rejects_empty_name(self):
        rc = cli_main.run(["init", ""])
        assert rc == 1

    @pytest.mark.parametrize("absolute", [False, True])
    def test_init_keeps_timing_template_inside_project(self, tmp_path, absolute):
        project = tmp_path / "project"
        name = str(tmp_path / "outside") if absolute else "../outside"
        assert cli_main.run(["init", str(project), "--design-name", name]) == 1
        assert list(tmp_path.iterdir()) == []

    def test_init_uses_basename_for_design_name(self, tmp_path):
        project_path = str(tmp_path / "subdir" / "mydesign")
        rc = cli_main.run(["init", project_path])
        assert rc == 0
        toml = (tmp_path / "subdir" / "mydesign" / "ecc.toml").read_text()
        assert 'name = "mydesign"' in toml
        assert 'top = "mydesign"' in toml

    def test_init_replaces_selected_empty_directory_atomically(self, tmp_path):
        project = tmp_path / "selected"
        project.mkdir(mode=0o750)

        assert cli_main.run(["init", str(project)]) == 0

        assert (project / "ecc.toml").is_file()
        assert (project / "project.json").is_file()
        assert project.stat().st_mode & 0o777 == 0o750

    def test_init_rejects_nonempty_directory_without_partial_writes(self, tmp_path):
        project = tmp_path / "occupied"
        project.mkdir()
        (project / "keep.txt").write_text("keep")

        assert cli_main.run(["init", str(project)]) == 1

        assert (project / "keep.txt").read_text() == "keep"
        assert not (project / "ecc.toml").exists()
        assert not (project / "project.json").exists()

    def test_init_builds_valid_mpc_snapshot(self, tmp_path):
        mpc = tmp_path / "mpc"
        (mpc / "spec").mkdir(parents=True)
        (mpc / "spec" / "spec.json.in").write_text(
            json.dumps(
                {
                    "resource_id": "mpc:frame",
                    "version": "1.0.0",
                    "number": 1,
                    "designs": [{"design_name": "frame", "core_template": {"minimum_area": 100}}],
                }
            )
        )
        project = tmp_path / "project"

        rc = cli_main.run(
            [
                "init",
                str(project),
                "--mpc-resource-id",
                "mpc:frame",
                "--mpc-display-name",
                "Frame",
                "--mpc-version",
                "1.0.0",
                "--mpc-root",
                str(mpc),
                "--mpc-design-index",
                "0",
            ]
        )

        assert rc == 0
        manifest = json.loads((project / "project.json").read_text())
        assert manifest["base_design"]["clock"] == "clk"
        assert manifest["mpc"]["contract_version"] == "legacy_spec_v0"
        assert manifest["mpc"]["design"] == {"index": 0, "design_name": "frame"}
        assert manifest["mpc"]["core_template"] == {"minimum_area": 100}

    def test_init_mpc66_uses_interface_clock_and_macro_metadata(self, tmp_path):
        kit = tmp_path / "kit"
        kit.mkdir()
        macro = kit / "custom.json"
        macro.write_text(json.dumps({"cell": "top", "interface": "mpc66-v1"}))
        project = tmp_path / "project"

        assert (
            cli_main.run(
                [
                    "init",
                    str(project),
                    "--mpc-contract-version",
                    "mpc66_v1",
                    "--mpc-interface",
                    "mpc66-v1",
                    "--mpc-root",
                    str(kit),
                    "--mpc-macro-json",
                    "custom.json",
                    "--mpc-uid",
                    "user-1",
                    "--mpc-cell",
                    "top",
                ]
            )
            == 0
        )
        manifest = json.loads((project / "project.json").read_text())
        assert manifest["mpc"] == {
            "contract_version": "mpc66_v1",
            "interface_name": "mpc66-v1",
            "resource_id": "mpc:mpc-user-kit",
            "display_name": "MPC66 User Kit",
            "installed_version": "v1",
            "path": str(kit),
            "macro_path": str(macro),
            "uid": "user-1",
            "cell_name": "top",
        }
        assert manifest["base_design"]["clock"] == "clock"
        assert (
            "create_clock -name CLK_clock -period 10 [get_ports clock]"
            in (project / SDC_INPUT_FILENAME).read_text()
        )

    def test_init_mpc66_rejects_mixed_flags_without_publishing_project(self, tmp_path, capsys):
        project = tmp_path / "project"
        assert (
            cli_main.run(
                [
                    "init",
                    str(project),
                    "--mpc-interface",
                    "mpc66-v1",
                    "--mpc-design-index",
                    "0",
                    "--plain",
                ]
            )
            == 1
        )
        assert "mpc_invalid" in capsys.readouterr().out
        assert not project.exists()
