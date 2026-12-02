import json

from chipcompiler.cli import main as cli_main


def test_workspace_list_uses_declarations(tmp_path, manifest_stubs, capsys):
    manifest_stubs.write(
        tmp_path,
        [
            manifest_stubs.entry(tmp_path, "latest"),
            manifest_stubs.entry(tmp_path, "previous", status="archived"),
        ],
    )

    assert cli_main.run(["workspace", "list", "--project", str(tmp_path), "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == [
        {
            "workspace_id": "latest",
            "status": "success",
            "path": str(tmp_path / "latest"),
            "active": True,
            "default": True,
        },
        {
            "workspace_id": "previous",
            "status": "archived",
            "path": str(tmp_path / "previous"),
            "active": False,
            "default": False,
        },
    ]


def test_workspace_list_plain_from_project_subdirectory(
    tmp_path, manifest_stubs, monkeypatch, capsys, plain_records
):
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "ws_0001")])
    monkeypatch.chdir(tmp_path / "rtl")

    assert cli_main.run(["workspace", "list", "--plain"]) == 0

    assert plain_records(capsys.readouterr().out) == [
        {
            "workspace_id": "ws_0001",
            "status": "success",
            "path": str(tmp_path / "ws_0001"),
            "active": "true",
            "default": "true",
        }
    ]
    assert cli_main.run(["workspace", "list"]) == 0
    assert capsys.readouterr().out == f"ws_0001 (success) [default]  {tmp_path / 'ws_0001'}\n"


def test_workspace_list_empty(tmp_path, manifest_stubs, capsys):
    manifest_stubs.write(tmp_path, [])
    args = ["workspace", "list", "--project", str(tmp_path)]

    assert cli_main.run([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli_main.run([*args, "--plain"]) == 0
    assert capsys.readouterr().out == ""
    assert cli_main.run(args) == 0
    assert capsys.readouterr().out == "No workspaces declared.\n"
