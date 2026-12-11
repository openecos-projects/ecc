from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main


@pytest.mark.parametrize(
    ("original", "replacement", "reason"),
    [
        ('clock_port = "clk"', 'sdc = 5\nclock_port = "clk"', "design.sdc must be a string"),
        ('rtl = ["rtl/gcd.v"]', 'rtl = ["rtl/gcd.v", 1]', "design.rtl must be an array"),
        ("[design]", "params = []\n\n[design]", "[params] must be a TOML table"),
        ("frequency_mhz = 100.0", "frequency_mhz = nan", "frequency_mhz must be greater than 0"),
    ],
)
def test_invalid_toml_value_fails_check_and_fresh_creation(
    create_cli_project, minimal_ics55_pdk_factory, tmp_path, capsys, original, replacement, reason
):
    project = Path(create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk")))
    config = project / "ecc.toml"
    text = config.read_text().replace('preset = "rtl2gds"', 'preset = "syn_sta"')
    config.write_text(text.replace(original, replacement, 1))
    options = ["--project", str(project), "--plain"]
    capsys.readouterr()

    for command in (["check"], ["workspace", "create", "trial"], ["run", "--workspace", "trial"]):
        assert cli_main.run([*command, *options]) == 1
        assert reason in capsys.readouterr().out

    assert not (project / "trial").exists()
    assert not (project / "project.json").exists()
