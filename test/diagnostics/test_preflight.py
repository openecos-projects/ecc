import subprocess

import pytest


def test_producer_state_changes_recovery(set_flow, inspect_project):
    names = ["synthesis", "pre_floorplan"]
    set_flow(names)
    rc, report = inspect_project("workspace", "check")
    assert rc == 0, report["diagnostics"]
    assert any(
        c["step"] == names[1] and c["status"] == "pending_upstream" for c in report["checks"]
    )
    set_flow(names, synthesis={"state": "Success"})
    rc, report = inspect_project("workspace", "check", "source")
    assert rc == 1 and report["earliest_blocked_step"] == names[0]
    [missing] = [d for d in report["diagnostics"] if d["code"] == "step.upstream_artifact_missing"]
    assert (
        missing["cause_step"],
        missing["blocked_steps"],
        missing["recovery_start_step"],
        missing["actions"][0]["id"],
    ) == (names[0], names[1:], names[0], "rerun_producer")
    set_flow(names, synthesis={"state": "Invalid"})
    rc, report = inspect_project("workspace", "check")
    assert rc == 1 and any(d["code"] == "step.upstream_invalid" for d in report["diagnostics"])


def test_missing_external_input(set_flow, inspect_project):
    set_flow(["post_floorplan"])
    rc, report = inspect_project("workspace", "check")
    assert rc == 1
    record = next(d for d in report["diagnostics"] if d["code"] == "step.input_missing")
    assert record["facts"]["input"] == "def"
    assert record["cause_step"] == "post_floorplan"


def test_snapshot_changes(project, inspect_project, set_flow):
    set_flow(["synthesis"])
    (project / "rtl/gcd.v").write_text("module gcd; endmodule")
    rc, report = inspect_project("workspace", "check")
    assert rc == 0
    [drift] = report["diagnostics"]
    assert drift["facts"] == {
        "changed_files": '["gcd.v"]',
        "removed_files": "[]",
        "added_files": "[]",
        "changed_count": 1,
        "removed_count": 0,
        "added_count": 0,
    }
    assert [a["id"] for a in drift["actions"]] == ["refresh_workspace", "create_new_workspace"]
    (project / "rtl/new.v").touch()
    toml = project / "ecc.toml"
    toml.write_text(toml.read_text().replace("rtl/gcd.v", "rtl/new.v"))
    _, report = inspect_project("workspace", "check")
    assert report["diagnostics"][0]["facts"] == {
        "changed_files": "[]",
        "removed_files": '["gcd.v"]',
        "added_files": '["new.v"]',
        "changed_count": 0,
        "removed_count": 1,
        "added_count": 1,
    }


@pytest.mark.parametrize("timeout", [True, False])
def test_deep_only_runs_yosys_in_scratch(monkeypatch, project, set_flow, inspect_project, timeout):
    from types import SimpleNamespace

    from chipcompiler.diagnostics import semantics
    from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner

    set_flow(["synthesis"])
    cwd = []
    monkeypatch.setattr(semantics, "get_yosys_runtime", lambda: (["yosys"], {}))

    def yosys(self, spec):
        cwd.append(spec.cwd)
        assert not spec.cwd.is_relative_to(project)
        assert spec.timeout_sec == 30
        assert not spec.inherit_env and spec.env == {}
        assert str(project / "source/origin/gcd.v") in spec.argv
        stderr = spec.cwd / "stderr.log"
        stderr.write_text("Unknown module missing")
        return SimpleNamespace(timed_out=timeout, raw_returncode=1, stderr_log_path=stderr)

    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", yosys)
    assert inspect_project("workspace", "check")[0] == 0 and not cwd
    rc, report = inspect_project("workspace", "check", "--mode", "deep")
    assert not cwd[0].exists()
    assert rc == (0 if timeout else 1)
    assert next(c["status"] for c in report["checks"] if c["id"] == "synthesis.hierarchy") == (
        "unverified" if timeout else "blocker"
    )


def test_synthesis_only_in_spaced_workspace_ignores_layout_views(
    project, set_flow, inspect_project
):
    import json

    set_flow(["synthesis"])
    path = project / "synthesis only"
    (project / "source").rename(path)
    manifest = project / "project.json"
    payload = json.loads(manifest.read_text())
    payload["workspaces"][0]["workspace_path"] = str(path)
    manifest.write_text(json.dumps(payload))
    for view in (project.parent / "pdk").rglob("*.layermap"):
        view.unlink()
    rc, report = inspect_project("workspace", "check")
    assert (rc, report["status"], report["diagnostics"]) == (0, "ready", [])


def test_check_reports_held_lock_and_corrupt_derived_config(project, set_flow, inspect_project):
    from chipcompiler.utility.workspace_lock import workspace_lock

    set_flow(["synthesis"])
    (project / "source/config/db_ecc.json").write_text("invalid json")
    with workspace_lock(project / "source"):
        rc, report = inspect_project("workspace", "check")
    assert rc == 1
    assert {d["code"] for d in report["diagnostics"]} >= {"workspace_busy", "config"}


def test_single_to_multiple_rtl_reports_only_added_source(project, inspect_project, set_flow):
    set_flow(["synthesis"])
    (project / "rtl/extra.sv").write_text("module extra; endmodule")
    toml = project / "ecc.toml"
    toml.write_text(toml.read_text().replace('["rtl/gcd.v"]', '["rtl/gcd.v", "rtl/extra.sv"]'))
    rc, report = inspect_project("workspace", "check")
    assert rc == 0
    [drift] = report["diagnostics"]
    assert drift["facts"] == {
        "changed_files": "[]",
        "added_files": '["rtl/extra.sv"]',
        "removed_files": "[]",
        "changed_count": 0,
        "added_count": 1,
        "removed_count": 0,
    }


def test_snapshot_filename_with_comma_roundtrips_unambiguously(project, inspect_project, set_flow):
    import json

    set_flow(["synthesis"])
    comma_rtl = project / "rtl/alu,rev2.v"
    comma_rtl.write_text("module alu; endmodule")
    toml = project / "ecc.toml"
    toml.write_text(toml.read_text().replace('["rtl/gcd.v"]', '["rtl/gcd.v", "rtl/alu,rev2.v"]'))
    rc, report = inspect_project("workspace", "check")
    assert rc == 0
    [drift] = report["diagnostics"]
    assert drift["facts"]["added_count"] == 1
    assert json.loads(drift["facts"]["added_files"]) == ["rtl/alu,rev2.v"]
    rc, refresh = inspect_project("workspace", "repair", "source", "--action", "refresh_workspace")
    assert rc == 0
    added_targets = [c["target"] for c in refresh["changes"] if c["change"] == "added_files"]
    assert added_targets == ["rtl/alu,rev2.v"]


def test_real_yosys_elaboration_uses_frozen_design(project, set_flow, inspect_project):
    from chipcompiler.tools.yosys.utility import get_yosys_command

    yosys_cmd = get_yosys_command()
    if not yosys_cmd:
        pytest.skip("Yosys is unavailable")
    probe = subprocess.run([*yosys_cmd, "-V"], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("Yosys executable is not runnable in this environment")
    set_flow(["synthesis"])
    assert inspect_project("workspace", "check", "--mode", "deep")[0] == 0
    (project / "source/origin/gcd.v").write_text("module gcd; missing_submodule inst(); endmodule")
    rc, report = inspect_project("workspace", "check", "--mode", "deep")
    assert rc == 1
    [failure] = [d for d in report["diagnostics"] if d["code"] == "synthesis.hierarchy"]
    assert "missing_submodule" in failure["summary"]
