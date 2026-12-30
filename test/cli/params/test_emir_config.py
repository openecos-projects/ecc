"""External EMIR inputs use the regular parameter CLI and TOML persistence."""

import json
import tomllib
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main


def test_emir_external_ploc_parameter_round_trip(ready_project):
    project = ["--project", str(ready_project)]
    (ready_project / "process.tech").touch()
    technology = str(ready_project / "process.tech")
    ploc = str(ready_project.parent / "imported grid" / "power.ploc")
    assert cli_main.run(["param", "set", "emir.technology_file_path", technology, *project]) == 0
    assert cli_main.run(["param", "set", "emir.ploc_file_path", ploc, *project]) == 0

    config = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert config["params"]["emir"] == {
        "technology_file_path": technology,
        "ploc_file_path": ploc,
    }

    assert cli_main.run(["param", "unset", "emir.ploc_file_path", *project]) == 0

    config = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert config["params"]["emir"] == {"technology_file_path": technology}


def test_emir_supply_returns_round_trip(ready_project):
    project = ["--project", str(ready_project)]
    mapping = {"VDD": "VSS", "VDDIO": "VSSIO"}
    assert (
        cli_main.run(["param", "set", "emir.supply_ground_nets", json.dumps(mapping), *project])
        == 0
    )
    config = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert config["params"]["emir"] == {"supply_ground_nets": mapping}
    assert cli_main.run(["param", "unset", "emir.supply_ground_nets", *project]) == 0
    config = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert "supply_ground_nets" not in config.get("params", {}).get("emir", {})


def test_emir_exploratory_contact_policy_round_trip(ready_project):
    project = ["--project", str(ready_project)]
    key = "emir.allow_unmapped_pg_pins"
    for text, value in [("true", True), ("false", False)]:
        assert cli_main.run(["param", "set", key, text, *project]) == 0
        config = tomllib.loads((ready_project / "ecc.toml").read_text())
        assert config["params"]["emir"] == {"allow_unmapped_pg_pins": value}
    assert cli_main.run(["param", "unset", key, *project]) == 0
    config = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert config.get("params", {}).get("emir", {}) == {}


@pytest.mark.parametrize("workspace", [False, True], ids=["project", "workspace"])
def test_emir_technology_requires_real_file_and_can_be_unset(
    tmp_path, minimal_ics55_pdk_factory, create_cli_project, capsys, workspace
):
    from chipcompiler.data.artifacts.names import SYNTHETIC_TECHNOLOGY_NAME

    project = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"))
    target = ["--project", project, "--json"]
    config = Path(project) / "ecc.toml"
    if workspace:
        assert cli_main.run(["workspace", "create", "baseline", *target]) == 0
        target.extend(["--workspace", "baseline"])
        config = Path(project) / "baseline/config/emir_ecc.json"

    key = "emir.technology_file_path"
    synthetic = tmp_path / "config" / SYNTHETIC_TECHNOLOGY_NAME
    synthetic.parent.mkdir()
    synthetic.touch()
    original = config.read_bytes()
    capsys.readouterr()
    for value in (
        "",
        "process.tech",
        str(tmp_path / "missing.tech"),
        str(tmp_path),
        str(synthetic),
    ):
        assert cli_main.run(["param", "set", key, value, *target]) == 1
        error = json.loads(capsys.readouterr().out)[0]
        assert (error["error"], error["param"]) == ("invalid_value", key)
        assert config.read_bytes() == original

    technology = tmp_path / "process.tech"
    technology.touch()
    assert cli_main.run(["param", "set", key, str(technology), *target]) == 0
    assert str(technology) in config.read_text()
    assert cli_main.run(["param", "unset", key, *target]) == 0
    assert str(technology) not in config.read_text()
