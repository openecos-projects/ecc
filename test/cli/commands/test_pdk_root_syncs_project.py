"""`ecc pdk set-root` / `unset` keep `project.json` in step with `ecc.toml` (#541)."""

import json

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.toml_edit import set_pdk_root


@pytest.fixture
def project_dir(tmp_path, monkeypatch):
    """A new project as `ecc init` makes it, with its RTL declared."""
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )
    project = tmp_path / "demo"
    assert cli_main.run(["init", str(project)]) == 0
    (project / "demo.v").write_text("module demo(input clk); endmodule\n")
    assert cli_main.run(["project", "set", "design.rtl", "demo.v", "--project", str(project)]) == 0
    return project


@pytest.fixture
def pdk_root(tmp_path):
    root = tmp_path / "pdk"
    root.mkdir()
    return root


def _manifest_pdk_root(project_dir) -> str:
    return json.loads((project_dir / "project.json").read_text())["base_design"]["pdk_root"]


def _divergence_warnings(project_dir, capsys, plain_records) -> int:
    capsys.readouterr()
    assert cli_main.run(["check", "--project", str(project_dir), "--plain"]) == 0
    records = plain_records(capsys.readouterr().out)
    return sum(r.get("warning") == "config_layer_diverged" for r in records)


def test_set_root_updates_project_json(project_dir, pdk_root, capsys, plain_records):
    assert cli_main.run(["pdk", "set-root", str(pdk_root), "--project", str(project_dir)]) == 0

    assert _manifest_pdk_root(project_dir) == str(pdk_root)
    assert _divergence_warnings(project_dir, capsys, plain_records) == 0


def test_unset_clears_project_json(project_dir, pdk_root, capsys, plain_records, monkeypatch):
    assert cli_main.run(["pdk", "set-root", str(pdk_root), "--project", str(project_dir)]) == 0

    assert cli_main.run(["pdk", "unset", "--project", str(project_dir)]) == 0

    assert _manifest_pdk_root(project_dir) == ""
    monkeypatch.setenv("ECC_PDK_ROOT", str(pdk_root))
    assert _divergence_warnings(project_dir, capsys, plain_records) == 0


def test_set_root_repairs_a_project_left_diverged(project_dir, pdk_root, capsys, plain_records):
    # What `ecc pdk set-root` used to do: write ecc.toml and leave project.json behind.
    config = project_dir / "ecc.toml"
    config.write_text(set_pdk_root(config.read_text(), str(pdk_root)))
    assert _divergence_warnings(project_dir, capsys, plain_records) == 1

    assert cli_main.run(["pdk", "set-root", str(pdk_root), "--project", str(project_dir)]) == 0

    assert _divergence_warnings(project_dir, capsys, plain_records) == 0
