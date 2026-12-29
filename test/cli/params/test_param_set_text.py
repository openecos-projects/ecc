"""Default text rendering of ``ecc param set``, ``unset``, and ``apply``."""

from pathlib import Path

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.rendering.pretty import render_param_set_text
from test.cli.params.test_workspace_commands import _Flow, _workspace, _write_manifest


def _project_with_workspace(create_cli_project, monkeypatch) -> str:
    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", lambda _path: workspace)
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", lambda _workspace: None
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)
    return project_dir


def test_workspace_param_set_and_unset_text_report_workspace_and_invalidation(
    capsys, create_cli_project, monkeypatch
):
    project_dir = _project_with_workspace(create_cli_project, monkeypatch)

    rc = cli_main.run(
        [
            "param",
            "set",
            "placement:place.target_density",
            "0.65",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
        ]
    )
    assert rc == 0
    set_out = capsys.readouterr().out
    assert "set placement:place.target_density = 0.65 (workspace baseline)" in set_out
    assert "(ecc.toml)" not in set_out
    assert "from step: placement" in set_out
    assert "invalidated steps: placement" in set_out

    rc = cli_main.run(
        [
            "param",
            "unset",
            "placement:place.target_density",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
        ]
    )
    assert rc == 0
    unset_out = capsys.readouterr().out
    assert "unset placement:place.target_density (restored 0.2 in workspace baseline)" in unset_out
    assert "now default" not in unset_out
    assert "from step: placement" in unset_out
    assert "invalidated steps:" in unset_out

    rc = cli_main.run(
        [
            "param",
            "unset",
            "placement:place.target_density",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
        ]
    )
    assert rc == 0
    noop_out = capsys.readouterr().out
    assert "placement:place.target_density: no override to remove (workspace baseline)" in noop_out


def test_project_param_set_and_apply_text_show_scope_notes_and_warnings(ready_project, capsys):
    rc = cli_main.run(
        ["param", "set", "floorplan.core_util", "0.65", "--project", str(ready_project)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "set floorplan.core_util = 0.65 (ecc.toml)" in out
    assert "note: existing workspaces ignore ecc.toml params;" in out

    rc = cli_main.run(
        [
            "param",
            "apply",
            "--project",
            str(ready_project),
            "--set",
            "design.frequency_mhz=250",
            "--set",
            "floorplan.core_util=0.55",
        ]
    )
    assert rc == 0
    apply_out = capsys.readouterr().out
    assert "warning (timing_inputs_override_design):" in apply_out
    assert "applied parameters (ecc.toml): design.frequency_mhz, floorplan.core_util" in apply_out


def test_render_param_set_text_formats_workspace_apply_and_project_workspaces(capsys):
    render_param_set_text(
        [
            {
                "status": "applied",
                "scope": "workspace",
                "workspace_id": "baseline",
                "workspace": "/tmp/proj/baseline",
                "workspace_revision": 4,
            }
        ]
    )
    assert (
        capsys.readouterr().out.strip() == "applied parameters to workspace baseline (revision 4)"
    )

    render_param_set_text(
        [
            {
                "param": "cts.max_fanout",
                "value": 16,
                "status": "set",
                "source": "ecc.toml",
                "registered_workspaces": "baseline, exp1",
                "workspace_hint": "use --workspace NAME",
            }
        ]
    )
    out = capsys.readouterr().out
    assert "set cts.max_fanout = 16 (ecc.toml)" in out
    assert "registered workspaces: baseline, exp1" in out
    assert "note: use --workspace NAME" in out
