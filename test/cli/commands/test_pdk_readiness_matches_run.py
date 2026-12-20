"""The commands that judge a PDK agree with the `ecc run` that would use it."""

from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.inspection import env_probe
from chipcompiler.cli.project import run_preflight
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.cli.project.run_preflight import pdk_issues as real_pdk_issues
from chipcompiler.cli.project.run_preflight import (
    pdk_issues_for_config as real_pdk_issues_for_config,
)

NO_LAYER_MAP = (
    "pdk-layermap: Set pdk.overrides.mapping_file to the PDK GDS layer map "
    "(for example techfile/icsprout55.layermap)."
)


def _rcx_inputs(pdk_root):
    from chipcompiler.data.pdk import PDK_ICS55
    from chipcompiler.data.workspace.rcx_config import missing_rcx_inputs

    return missing_rcx_inputs(PDK_ICS55(pdk_root))


@pytest.fixture
def pdk_root(tmp_path, monkeypatch, minimal_ics55_pdk_factory):
    """A PDK with every file a flow reads except the GDS layer map of filler and harden."""
    monkeypatch.setattr(run_preflight, "pdk_issues_for_config", real_pdk_issues_for_config)
    monkeypatch.setattr(run_preflight, "pdk_issues", real_pdk_issues)
    root = minimal_ics55_pdk_factory(tmp_path / "pdk")
    for path in _rcx_inputs(root):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return root


@pytest.fixture
def project_dir(pdk_root, create_cli_project):
    return create_cli_project(pdk_root=pdk_root)


def _records(args, capsys, plain_records):
    capsys.readouterr()
    rc = cli_main.run([*args, "--plain"])
    return rc, plain_records(capsys.readouterr().out)


def _probe_pdk(project_dir):
    result = env_probe.probe_pdk(load_project_config(f"{project_dir}/ecc.toml"))
    return result.status, result.remediation


def test_run_refuses_a_pdk_without_the_layer_map(project_dir, capsys, plain_records):
    rc, records = _records(["run", "--project", project_dir], capsys, plain_records)

    assert (rc, records[0]["error"], records[0]["reason"]) == (1, "env_not_ready", NO_LAYER_MAP)
    assert not Path(project_dir, "default").exists()


def test_check_refuses_the_pdk_that_run_refuses(project_dir, capsys, plain_records):
    rc, records = _records(["check", "--project", project_dir], capsys, plain_records)

    assert rc == 1
    assert [(r["check"], r["status"], r["reason"]) for r in records] == [
        ("config", "fail", NO_LAYER_MAP)
    ]


def test_pdk_verify_refuses_the_pdk_that_run_refuses(project_dir, capsys, plain_records):
    rc, records = _records(["pdk", "verify", "--project", project_dir], capsys, plain_records)

    assert rc == 1
    assert (records[1]["pdk"], records[1]["status"], records[1]["reason"]) == (
        "verify",
        "incomplete",
        NO_LAYER_MAP,
    )


def test_pdk_set_root_names_what_run_would_miss(project_dir, pdk_root, capsys, plain_records):
    rc, records = _records(
        ["pdk", "set-root", str(pdk_root), "--project", project_dir], capsys, plain_records
    )

    assert rc == 0  # advisory: set-root still succeeds
    assert (records[1]["status"], records[1]["reason"]) == ("incomplete", NO_LAYER_MAP)


def test_doctor_refuses_the_pdk_that_run_refuses(project_dir):
    assert _probe_pdk(project_dir) == (env_probe.FAIL, NO_LAYER_MAP)


def test_the_layer_map_makes_the_pdk_ready(project_dir, pdk_root, capsys, plain_records):
    layer_map = pdk_root / "techfile" / "icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.write_text("")

    assert _records(["check", "--project", project_dir], capsys, plain_records)[0] == 0
    assert _records(["pdk", "verify", "--project", project_dir], capsys, plain_records)[0] == 0
    assert _probe_pdk(project_dir) == (env_probe.PASS, "")


def test_a_flow_that_writes_no_gds_needs_no_layer_map(project_dir, capsys, plain_records):
    assert cli_main.run(["project", "set", "flow.preset", "syn_sta", "--project", project_dir]) == 0

    assert _records(["check", "--project", project_dir], capsys, plain_records)[0] == 0
    assert _records(["pdk", "verify", "--project", project_dir], capsys, plain_records)[0] == 0
    assert _probe_pdk(project_dir) == (env_probe.PASS, "")


def test_macro_layout_warning_precedes_streamout(project_dir, pdk_root, capsys, plain_records):
    import klayout.db as db

    from chipcompiler.data.pdk import PDK_ICS55

    views = PDK_ICS55(pdk_root)
    layer_map = pdk_root / "techfile" / "icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.touch()
    views.lefs[0].write_text("MACRO MEM\n CLASS BLOCK ;\nEND MEM\n")
    layout = db.Layout()
    layout.create_cell("INV")
    for path in views.gds:
        layout.write(str(path))

    for command in (["pdk", "verify"], ["check"]):
        rc, records = _records([*command, "--project", project_dir], capsys, plain_records)
        assert rc == 0
        assert records[-1]["warning"] == "missing_macro_gds"
        assert "MEM" in records[-1]["reason"]
        assert "pdk.gds" in records[-1]["reason"]

    assert not (Path(project_dir) / "default").exists()
    layout.create_cell("MEM")
    layout.write(str(views.gds[-1]))
    for command in (["pdk", "verify"], ["check"]):
        rc, records = _records([*command, "--project", project_dir], capsys, plain_records)
        assert rc == 0
        assert all(r.get("warning") != "missing_macro_gds" for r in records)


def test_every_judge_refuses_a_pdk_without_an_rcx_corner_file(
    project_dir, pdk_root, capsys, plain_records
):
    layer_map = pdk_root / "techfile" / "icsprout55.layermap"
    layer_map.touch()
    process_file = pdk_root / "techfile" / "ICsprout55_TYP.tech"
    process_file.unlink()
    reason = f"pdk-rcx: {process_file.relative_to(pdk_root)}"

    rc, records = _records(["run", "--project", project_dir], capsys, plain_records)
    assert (rc, records[0]["error"]) == (1, "env_not_ready")
    assert records[0]["reason"].startswith(reason)
    assert not Path(project_dir, "default").exists()
    rc, records = _records(["pdk", "verify", "--project", project_dir], capsys, plain_records)
    assert (rc, records[1]["status"]) == (1, "incomplete")
    assert records[1]["reason"].startswith(reason)
    rc, records = _records(["check", "--project", project_dir], capsys, plain_records)
    assert rc == 1
    assert records[0]["reason"].startswith(reason)
    status, remediation = _probe_pdk(project_dir)
    assert status == env_probe.FAIL
    assert remediation.startswith(reason)


def test_a_flow_without_rcx_needs_no_rcx_corner_files(project_dir, pdk_root, capsys, plain_records):
    for path in pdk_root.glob("techfile/ICsprout55_*"):
        path.unlink()
    assert cli_main.run(["project", "set", "flow.preset", "syn_sta", "--project", project_dir]) == 0

    assert _records(["pdk", "verify", "--project", project_dir], capsys, plain_records)[0] == 0
