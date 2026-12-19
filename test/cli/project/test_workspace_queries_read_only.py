import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.data.parameter import save_parameter
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.workspace.parameters import update_workspace_param_value
from chipcompiler.data.workspace.transaction import (
    WorkspaceFileTransaction,
    recover_workspace_file_transaction,
)
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source

QUERIES = (
    ["param", "list"],
    ["param", "show", "cts.max_fanout"],
    ["param", "diff"],
    ["macro", "show"],
)


@pytest.mark.parametrize("ledger_state", ["valid", "missing", "invalid"])
def test_workspace_queries_leave_persisted_files_unchanged(completed_source, ledger_state):
    project, source, _steps = completed_source
    flow = source / "home" / "flow.json"
    if ledger_state == "missing":
        flow.unlink()
    elif ledger_state == "invalid":
        flow.write_text("{invalid")

    def files():
        return {
            path.relative_to(source): path.read_bytes()
            for path in source.rglob("*")
            if path.is_file()
        }

    before = files()
    sidecars = set(project.iterdir())
    for command in QUERIES:
        result = cli_main.run(
            [*command, "--project", str(project), "--workspace", "source", "--plain"]
        )
        if ledger_state == "valid":
            assert result == 0
        else:
            assert result in {0, 1, 23}
        assert files() == before
        assert set(project.iterdir()) == sidecars


def test_queries_refuse_pending_configuration_without_recovering_it(completed_source, capsys):
    project, source, _ = completed_source
    params = source / "home" / "params.toml"
    committed = params.read_bytes()
    workspace = load_workspace(source, read_only=True)
    transaction = WorkspaceFileTransaction.begin(source, [params])
    try:
        update_workspace_param_value(workspace, lookup_schema("cts.max_fanout"), 17)
        assert save_parameter(workspace.parameters)
    finally:
        # Simulate process exit, which releases its lock and leaves rollback files.
        transaction._release()
    uncommitted = params.read_bytes()
    assert uncommitted != committed
    target = ["--project", str(project), "--workspace", "source", "--plain"]

    capsys.readouterr()
    for command in QUERIES:
        assert cli_main.run([*command, *target]) == 1
        captured = capsys.readouterr()
        output = captured.out + captured.err
        assert "error=workspace_recovery_required" in output
        assert "ecc project reconcile" in output
        assert params.read_bytes() == uncommitted
        assert (transaction.backup / "home" / "params.toml").read_bytes() == committed

    recover_workspace_file_transaction(source)
    assert params.read_bytes() == committed
    assert cli_main.run(["param", "diff", *target]) == 0


def test_queries_refuse_an_active_configuration_writer(completed_source, capsys):
    project, source, _ = completed_source
    transaction = WorkspaceFileTransaction.begin(source, [source / "home" / "params.toml"])
    try:
        capsys.readouterr()
        result = cli_main.run(
            ["param", "diff", "--project", str(project), "--workspace", "source", "--plain"]
        )
        assert result == 20
        assert "error=workspace_busy" in capsys.readouterr().out
    finally:
        transaction.rollback()
