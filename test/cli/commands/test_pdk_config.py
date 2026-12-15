import json
import os
from typing import Any

import pytest

from chipcompiler.cli import main as cli_main


def _read_toml(project_dir):
    with open(os.path.join(project_dir, "ecc.toml")) as f:
        return f.read()


class TestPdkSetRoot:
    def test_set_root_writes_absolute_path(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project(pdk_root="")
        target = tmp_path / "my-pdk"
        target.mkdir()

        rc = cli_main.run(["pdk", "set-root", str(target), "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert data[0]["status"] == "set"
        assert data[0]["path"] == str(target)
        assert f'root = "{target}"' in _read_toml(project_dir)

    def test_set_root_expands_relative_path(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project(pdk_root="")
        target = tmp_path / "rel-pdk"
        target.mkdir()
        monkeypatch.chdir(tmp_path)

        rc = cli_main.run(["pdk", "set-root", "rel-pdk", "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert data[0]["path"] == str(target)
        assert f'root = "{target}"' in _read_toml(project_dir)

    def test_set_root_rejects_missing_directory(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project(pdk_root="")

        rc = cli_main.run(
            ["pdk", "set-root", str(tmp_path / "nope"), "--project", project_dir, "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "invalid_pdk_path"

    def test_set_root_warns_on_incomplete_contents(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project(pdk_root="")
        target = tmp_path / "bare-pdk"  # exists but has no LEF/liberty
        target.mkdir()
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: "PDK has no liberty files",
        )

        rc = cli_main.run(["pdk", "set-root", str(target), "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0  # advisory: set-root still succeeds
        assert data[0]["status"] == "set"
        assert data[1]["status"] == "incomplete"
        assert "[pdk.overrides]" in data[1]["hint"]

    def test_set_root_preserves_other_keys(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project(pdk_root="/old/location")

        rc = cli_main.run(["pdk", "set-root", str(tmp_path), "--project", project_dir, "--plain"])

        toml = _read_toml(project_dir)
        assert rc == 0
        assert 'name = "ics55"' in toml  # sibling keys untouched
        assert "/old/location" not in toml
        assert f'root = "{tmp_path}"' in toml


class TestPdkShow:
    def test_show_reports_ecc_toml_source(
        self, tmp_path, capsys, minimal_ics55_pdk_factory, create_cli_project, plain_records
    ):
        project_dir = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk-a"))
        rc = cli_main.run(["pdk", "show", "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0
        record = data[0]
        assert record["name"] == "ics55"
        assert record["source"] == "ecc.toml"
        assert record["root"] == str(tmp_path / "pdk-a")
        assert data[1]["status"] == "pass"

    def test_show_reports_env_source(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project(pdk_root="")
        env_dir = tmp_path / "env-pdk"
        env_dir.mkdir()
        monkeypatch.setenv("ECC_PDK_ROOT", str(env_dir))
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )

        rc = cli_main.run(["pdk", "show", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["source"] == "ECC_PDK_ROOT"
        assert record["root"] == str(env_dir)

    def test_show_rejects_missing_repo_default_without_displaying_path(
        self, tmp_path, capsys, monkeypatch, plain_records
    ):
        from chipcompiler.cli.command_handlers import pdk

        project_dir = tmp_path / "not-a-project"
        project_dir.mkdir()
        missing_root = tmp_path / "repo/pdk/icsprout55-pdk"
        monkeypatch.setattr(
            pdk,
            "__file__",
            str(tmp_path / "repo/ecc/chipcompiler/cli/command_handlers/pdk.py"),
        )
        monkeypatch.delenv("ECC_PDK_ROOT", raising=False)

        rc = cli_main.run(["pdk", "show", "--project", str(project_dir), "--plain"])

        output = capsys.readouterr().out
        assert rc == 1
        assert plain_records(output) == [
            {
                "kind": "error",
                "error": "pdk_root_unavailable",
                "reason": (
                    "no PDK root is configured; set [pdk] root in ecc.toml or export ECC_PDK_ROOT"
                ),
                "set_root": "ecc pdk set-root <path>",
            }
        ]
        assert str(missing_root) not in output

    def test_show_flags_missing_root(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project(pdk_root=str(tmp_path / "ghost"))  # never created
        monkeypatch.delenv("ECC_PDK_ROOT", raising=False)

        rc = cli_main.run(["pdk", "show", "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0  # show is advisory
        assert data[1]["status"] == "missing"
        assert "set-root" in data[1]["set_root"]

    def test_show_reports_unreadable_config(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project()

        def deny(_config_path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("chipcompiler.cli.project.config.load_project_config", deny)

        rc = cli_main.run(["pdk", "show", "--project", project_dir, "--plain"])

        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert records[0]["kind"] == "error"
        assert records[0]["error"] == "config_error"
        assert records[0]["reason"].startswith("unreadable project config:")
        assert records[0]["inspect"] == f"ecc check --project {project_dir}"


class TestPdkUnset:
    def test_unset_restores_empty_root(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project(pdk_root=str(tmp_path))

        rc = cli_main.run(["pdk", "unset", "--project", project_dir, "--plain"])

        data = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert data[0]["status"] == "unset"
        assert 'root = ""' in _read_toml(project_dir)

    def test_unset_then_show_falls_back_to_env(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project(pdk_root=str(tmp_path))
        env_dir = tmp_path / "env-pdk"
        env_dir.mkdir()
        monkeypatch.setenv("ECC_PDK_ROOT", str(env_dir))
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )

        cli_main.run(["pdk", "unset", "--project", project_dir, "--plain"])
        capsys.readouterr()
        rc = cli_main.run(["pdk", "show", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["source"] == "ECC_PDK_ROOT"


def test_pdk_verify_fails_closed_for_incomplete_contents(monkeypatch):
    from chipcompiler.cli.command_handlers import pdk
    from chipcompiler.cli.core.types import CommandResult

    monkeypatch.setattr(
        pdk,
        "show",
        lambda command_input, ctx: CommandResult.ok(
            [
                {"pdk": "show", "root": "/tmp/pdk"},
                {"pdk": "contents", "status": "incomplete", "reason": "missing tech"},
            ]
        ),
    )

    command_input: Any = None
    ctx: Any = None
    result = pdk.verify(command_input, ctx)

    assert result.exit_code == 1
    assert result.records[1]["pdk"] == "verify"


def test_pdk_show_and_verify_outside_project_work_for_ics55_and_sg13g2(
    tmp_path, capsys, monkeypatch, minimal_ics55_pdk_factory, plain_records
):
    outside = tmp_path / "no_project"
    outside.mkdir()
    ics55_root = minimal_ics55_pdk_factory(tmp_path / "ics55_pdk")
    monkeypatch.setenv("ECC_PDK_ROOT", str(ics55_root))

    for subcmd, expected_key in (("show", "contents"), ("verify", "verify")):
        rc = cli_main.run(["pdk", subcmd, "--project", str(outside), "--plain"])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["name"] == "ics55"
        assert records[0]["source"] == "ECC_PDK_ROOT"
        assert records[1]["pdk"] == expected_key
        assert records[1]["status"] == "pass"

    sg13g2_root = tmp_path / "sg13g2_pdk"
    for rel in (
        "libs.ref/sg13g2_stdcell/lef/sg13g2_tech.lef",
        "libs.ref/sg13g2_stdcell/lef/sg13g2_stdcell.lef",
        "libs.ref/sg13g2_stdcell/lib/sg13g2_stdcell_typ_1p20V_25C.lib",
    ):
        target = sg13g2_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("dummy\n", encoding="utf-8")
    monkeypatch.setenv("ECC_PDK_ROOT", str(sg13g2_root))

    rc = cli_main.run(["pdk", "verify", "--project", str(outside), "--plain"])
    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    assert records[0]["name"] == "sg13g2"
    assert records[1]["status"] == "pass"

    # Incomplete outside-project PDK fails verify closed and doctor remediation matches family.
    from chipcompiler.cli.inspection import env_probe

    incomplete_sg13 = tmp_path / "incomplete_sg13g2"
    (incomplete_sg13 / "libs.ref" / "sg13g2_stdcell").mkdir(parents=True)
    monkeypatch.setenv("ECC_PDK_ROOT", str(incomplete_sg13))
    rc = cli_main.run(["pdk", "verify", "--project", str(outside), "--plain"])
    assert rc == 1
    assert plain_records(capsys.readouterr().out)[1]["status"] == "incomplete"
    probe = env_probe.probe_pdk(None)
    assert probe.status == env_probe.FAIL
    assert "SG13G2" in probe.remediation
    assert "ICS55" not in probe.remediation

    # Inside a project with empty pdk.name, show/verify do not silently infer another family.
    unnamed_proj = tmp_path / "unnamed_proj"
    unnamed_proj.mkdir()
    (unnamed_proj / "ecc.toml").write_text(
        f'[design]\nname = "gcd"\n\n[pdk]\nname = ""\nroot = "{sg13g2_root}"\n',
        encoding="utf-8",
    )
    rc = cli_main.run(["pdk", "show", "--project", str(unnamed_proj), "--plain"])
    assert rc == 0
    shown = plain_records(capsys.readouterr().out)
    assert shown[0]["name"] == ""
    assert shown[1]["status"] == "incomplete"


def test_pdk_set_root_preserves_crlf_line_endings(tmp_path, capsys):
    project = tmp_path / "crlf_proj"
    project.mkdir()
    pdk_dir = tmp_path / "pdk_dir"
    pdk_dir.mkdir()
    toml_path = project / "ecc.toml"
    toml_path.write_bytes(
        b'[design]\r\nname = "gcd"\r\n\r\n[pdk]\r\nname = "ics55"\r\nroot = ""\r\n'
    )

    rc = cli_main.run(["pdk", "set-root", str(pdk_dir), "--project", str(project), "--plain"])
    capsys.readouterr()
    assert rc == 0
    written = toml_path.read_bytes()
    assert f'root = "{pdk_dir}"\r\n'.encode() in written
    assert b"\n" not in written.replace(b"\r\n", b"")


@pytest.mark.parametrize(
    "field,index", [("lefs", 1), ("lefs", 2), ("libs", 1), ("libs", 2), ("gds", 0), ("gds", -1)]
)
@pytest.mark.parametrize("release", ["v1", "v2"])
def test_verify_root_reports_expected_views(
    tmp_path, capsys, field, index, release, minimal_ics55_pdk_factory
):
    from chipcompiler.data.pdk import PDK_ICS55

    (tmp_path / "VERSION").write_text(f"ics55-{release}")
    if release == "v2":
        minimal_ics55_pdk_factory(tmp_path)
    views = PDK_ICS55(tmp_path)
    for path in [views.tech, *views.lefs, *views.libs, *views.gds]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    command = ["pdk", "verify", "--root", str(tmp_path), "--pdk", "ics55", "--json"]
    assert cli_main.run(command) == 0
    expected = {
        "pdk": "verify",
        "status": "pass",
        "reason": None,
        "tech_lef_path": str(views.tech),
        "lef_paths": list(map(str, views.lefs)),
        "lib_paths": list(map(str, views.libs)),
        "gds_paths": list(map(str, views.gds)),
        "missing_files": [],
    }
    if release == "v2":
        from chipcompiler.data.pdk.profiles import CORNERS

        expected.update(
            detected_pdk_profile="ics55-9t-standard",
            available_corners=list(CORNERS["standard"]),
            detected_pdk_extensions=[],
            available_ccs_packages=[],
            missing_pdk_tier=None,
            install_hint=None,
            invalid_files=[],
        )
    assert json.loads(capsys.readouterr().out)[-1] == expected
    missing = getattr(views, field)[index]
    missing.unlink()
    relative = str(missing.relative_to(tmp_path))
    with pytest.raises(ValueError) as error:
        views.validate()
    assert relative in str(error.value)
    assert cli_main.run(command) == 1
    record = json.loads(capsys.readouterr().out)[-1]
    if release == "v2":
        expected.update(detected_pdk_profile=None)
        if field == "libs":
            expected["available_corners"].remove("ss_v1p08_125c")
            expected.update(
                missing_pdk_tier="ics55-9t-nldm-core", install_hint="ecosup pdk add lite"
            )
    assert relative in record["reason"]
    assert record == {
        **expected,
        "status": "incomplete",
        "reason": record["reason"],
        "missing_files": [relative],
    }
