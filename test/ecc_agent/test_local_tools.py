import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import PolicyTier
from ecc_agent.tools.local_mutate import LocalMutate
from ecc_agent.tools.local_read import LocalRead
from ecc_agent.tools.runner import EccSubprocessRunner


@pytest.fixture
def project(tmp_path):
    manifest = tmp_path / "project.json"
    manifest.write_text(
        json.dumps(
            {
                "name": "gcd",
                "project_id": "gcd",
                "workspaces": [
                    {"workspace_id": "default", "workspace_path": "base"},
                    {
                        "workspace_id": "candidate",
                        "workspace_path": "variant",
                        "source_workspace_id": "default",
                    },
                ],
            }
        )
    )
    for name in ("base", "variant"):
        (tmp_path / name).mkdir()
    return tmp_path


@pytest.fixture
def local(project):
    runner = Mock(spec=EccSubprocessRunner)
    reader = LocalRead(project, runner, {"ecc_fe": None, "chipgeom_probe_cli": None})
    return reader, LocalMutate(reader, PolicyTier.CANDIDATE), runner


def test_local_read_uses_manifest_and_cli(project, local):
    reader, _, runner = local
    assert reader.list_projects({}) == [{"projectId": ".", "name": "gcd"}]
    assert reader.project_info({"projectId": "gcd"})["project_id"] == "gcd"
    reader.workspace_status({"workspaceId": "default"})
    runner.run.assert_called_once_with(
        "status",
        "--project",
        str(project),
        "--workspace",
        "default",
        "--json",
    )


def test_local_reports_params_and_log_paths(project, local):
    reader, _, runner = local
    args = {"workspaceId": "default"}
    reader.read_report({**args, "stepId": "cts"})
    runner.run.assert_called_with(
        "report", "step", "--project", str(project), "--workspace", "default", "--json", "--", "cts"
    )
    reader.param_list({**args, "all": True})
    runner.run.assert_called_with(
        "param", "list", "--project", str(project), "--workspace", "default", "--all", "--json"
    )
    log = project / "base" / "cts.log"
    log.write_text("a\nissue 1\nb\n")
    runner.run.return_value = [{"step": "cts", "source": "cts.log"}]
    assert reader.read_log({**args, "stepId": "cts", "query": "issue"}) == {
        "offset": 0,
        "logs": [{"path": "cts.log", "text": "issue 1", "totalBytes": 12}],
    }
    log.unlink()
    log.symlink_to(project / "project.json")
    with pytest.raises(ValueError, match="escapes"):
        reader.read_log({**args, "stepId": "cts"})


def test_param_diff_filters_by_step(local):
    reader, _, runner = local
    matches = [{"param": "cts.max_fanout", "value": 12}, {"param": "cts:buffer", "value": "BUF"}]
    runner.run.return_value = [*matches, {"param": "cts_extra.max_fanout", "value": 8}]

    assert reader.param_diff({"workspaceId": "default", "step": "cts"}) == matches


def test_candidate_defaults_and_run_enforcement(project, local):
    _, writer, runner = local

    def execute(*args, **_kwargs):
        if args[:2] == ("workspace", "fork"):
            manifest = project / "project.json"
            data = json.loads(manifest.read_text())
            data["workspaces"].append(
                {
                    "workspace_id": args[-1],
                    "workspace_path": args[-1],
                    "source_workspace_id": args[-2],
                }
            )
            manifest.write_text(json.dumps(data))
        return []

    runner.run.side_effect = execute
    assert writer.candidate_create({"workspaceId": "default", "candidateId": "cand_new"}) == {
        "candidateId": "cand_new",
        "workspace": [],
        "parameters": [],
    }
    assert "--set=flow.skip_display_plots=true" in runner.run.call_args.args
    with pytest.raises(ToolError, match="not a candidate"):
        writer.candidate_run({"candidateId": "default"})
    writer.candidate_run({"candidateId": "candidate"})
    runner.run.assert_called_with(
        "run",
        "--project",
        str(project),
        "--workspace",
        "candidate",
        "--resume",
        "--plain",
        plain=True,
        timeout=3600,
    )


def test_candidate_cannot_run_through_a_baseline_alias(project, local):
    _, writer, runner = local
    alias = project / "variant"
    alias.rmdir()
    alias.symlink_to(project / "base", target_is_directory=True)
    with pytest.raises(ToolError, match="shares a directory"):
        writer.candidate_run({"candidateId": "candidate"})
    runner.run.assert_not_called()


def test_local_adopt_preview_filters_display_only_changes(local):
    _, writer, runner = local
    runner.run.side_effect = [
        [
            {"param": "cts.max_fanout", "value": 12},
            {"param": "flow.skip_display_plots", "value": True},
            {"param": "routing.top_routing_layer", "value": "MET5"},
        ],
        [{"param": "sta.max_paths", "value": 500}],
    ]
    assert writer.candidate_adopt(
        {
            "workspaceId": "default",
            "candidateId": "candidate",
            "dryRun": True,
        }
    ) == {
        "workspaceId": "default",
        "candidateId": "candidate",
        "sets": ["cts.max_fanout=12", "routing.top_routing_layer=MET5"],
        "unsets": ["sta.max_paths"],
        "dryRun": True,
    }
    assert runner.run.call_count == 2


@pytest.mark.parametrize(
    ("source_metadata", "rtl_list"),
    [
        pytest.param(
            {"rtl": {"sources": ["macro.sv"]}, "sources": ["missing.sv"]}, [], id="nested"
        ),
        pytest.param({"rtl": {"sources": "missing.sv"}, "sources": ["macro.sv"]}, [], id="flat"),
        pytest.param({"sources": "missing.sv"}, ["macro/macro.sv"], id="base-design"),
    ],
)
def test_local_mpc_metadata_and_ports(project, local, source_metadata, rtl_list):
    reader, _, _ = local
    path = project / "project.json"
    manifest = json.loads(path.read_text())
    manifest["mpc"] = {
        "interface_name": "mpc66-v1",
        "resource_id": "mpc:66",
        "display_name": "Macro",
        "installed_version": "v1",
        "cell_name": "MacroTop",
        "path": "macro",
    }
    manifest["base_design"] = {"rtl_list": rtl_list}
    path.write_text(json.dumps(manifest))
    macro_dir = project / "macro"
    macro_dir.mkdir()
    (macro_dir / "macro.json").write_text(
        json.dumps(
            {
                "interface": "mpc66-v1",
                "top": "MacroTop",
                **source_metadata,
            }
        )
    )
    rtl = macro_dir / "macro.sv"
    rtl.write_text(
        "module MacroTop(input logic clock, reset, input [65:0] io_in,"
        "output logic [65:0] io_out, io_oe); endmodule"
    )
    assert reader.mpc_validate({}) == {
        "valid": True,
        "interface": "mpc66-v1",
        "top": "MacroTop",
        "issues": [],
    }
    rtl.write_text(rtl.read_text().replace("io_oe", "io_bad"))
    assert reader.mpc_validate({}) == {
        "valid": False,
        "interface": "mpc66-v1",
        "top": "MacroTop",
        "issues": ["MacroTop must declare the five mpc66-v1 signal ports"],
    }


def test_subprocess_runner_parses_json_and_times_out(tmp_path):
    runner = EccSubprocessRunner((sys.executable,), tmp_path, timeout=2)
    assert runner.run(
        "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", "a; $(echo injection)"
    ) == ["a; $(echo injection)"]
    with pytest.raises(ToolError, match="timed out"):
        runner.run("-c", "import time; time.sleep(10)", timeout=0.01)


def test_module_config_is_copy_ready_and_secret_free(monkeypatch):
    monkeypatch.setenv("ECC_API_TOKEN", "private-token")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "ecc_agent",
            "--mode",
            "cloud",
            "--cloud-url",
            "https://example.test/eda/",
            "--print-client-config",
            "claude-code",
        ],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "private-token" not in completed.stdout
    config = json.loads(completed.stdout)["mcpServers"]["ecc"]
    assert config["args"][-4:] == [
        "--cloud-url",
        "https://example.test/eda",
        "--token-env",
        "ECC_API_TOKEN",
    ]


def test_candidate_rolls_back_if_parameter_patch_fails(local, monkeypatch):
    _, writer, runner = local
    monkeypatch.setattr(writer, "_apply", Mock(side_effect=ToolError("bad value")))
    runner.run.side_effect = [[{"workspace_revision": 1}], "status=deleted\n"]
    with pytest.raises(ToolError, match="rolled back: bad value"):
        writer.candidate_create({"workspaceId": "default", "candidateId": "cand_invalid"})
    assert runner.run.call_count == 2
    assert runner.run.call_args.args[:2] == ("workspace", "delete")
    assert "--expected-revision=1" in runner.run.call_args.args
