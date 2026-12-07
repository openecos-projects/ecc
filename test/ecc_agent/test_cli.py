import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_CLOUD_ARGS = ("--mode", "cloud", "--cloud-url", "https://factory.openecos.com/eda")
_HTTP_ARGS = ("--transport", "http")


def _run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "ecc_agent", *args],
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("client", ["claude-code", "codex", "cursor"])
@pytest.mark.parametrize("token_env", ["ECC_API_TOKEN", "FACTORY_TOKEN"])
def test_cloud_http_client_config(client, token_env, monkeypatch):
    monkeypatch.setenv(token_env, "private-token")
    cloud_args = _CLOUD_ARGS
    if token_env != "ECC_API_TOKEN":
        cloud_args = (*cloud_args[:-1], cloud_args[-1] + "/", "--token-env", token_env)

    result = _run_cli(*cloud_args, *_HTTP_ARGS, "--print-client-config", client)

    assert result.returncode == 0, result.stderr
    assert "private-token" not in result.stdout
    url = "https://factory.openecos.com/eda/api/mcp"
    if client == "codex":
        assert tomllib.loads(result.stdout) == {
            "mcp_servers": {"ecc_cloud": {"url": url, "bearer_token_env_var": token_env}},
        }
    else:
        assert json.loads(result.stdout) == {
            "mcpServers": {
                "ecc-cloud": {
                    "type": "http",
                    "url": url,
                    "headers": {"Authorization": f"Bearer ${{{token_env}}}"},
                },
            },
        }


@pytest.mark.parametrize(
    "args",
    [("--mode", "local", "--print-client-config", "codex"), _CLOUD_ARGS],
)
def test_http_transport_requires_cloud_client_config(args):
    result = _run_cli(*args, *_HTTP_ARGS)

    assert result.returncode == 2
    assert result.stdout == ""
    assert "--transport http requires --mode cloud and --print-client-config" in result.stderr
