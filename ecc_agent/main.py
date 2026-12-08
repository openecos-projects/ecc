"""Serve MCP stdio or print local discovery and client configuration."""

import argparse
import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

from . import MCP_PROTOCOL_VERSIONS
from .cloud.client import CloudClient, validate_cloud_url
from .cloud.tools import CloudTools
from .mcp.protocol import serve
from .mcp.registry import Arguments, Registry, ToolHandler
from .mcp.server import Server
from .playbooks import load_playbooks
from .policy import OutputBudgeter, json_text, parse_policy
from .tools.local_configure import project_configure
from .tools.local_fastcheck import fastcheck
from .tools.local_mutate import LocalMutate
from .tools.local_read import LocalRead
from .tools.local_tune import LocalTune
from .tools.runner import EccSubprocessRunner, discover_optional_tools, resolve_ecc_bin
from .tools.schema import CANONICAL_TOOLS, FE_CHECK, GEOM_PROBE, ToolSpec
from .tools.sweep import LocalSweep
from .tools.tuning.worker import run_worker


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ecc-mcp", description=__doc__)
    parser.add_argument("--mode", choices=("local", "cloud"), default="local")
    parser.add_argument(
        "--transport", choices=("stdio", "http"), default="stdio", help="Client config transport"
    )
    parser.add_argument(
        "--policy",
        choices=("read-only", "candidate", "workspace-write"),
        default="read-only",
    )
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="Local project boundary")
    parser.add_argument("--cloud-url", help="ECC Cloud base URL")
    parser.add_argument(
        "--token-env", default="ECC_API_TOKEN", help="Bearer token environment name"
    )
    parser.add_argument("--max-output-bytes", type=int, default=16384)
    parser.add_argument("--ecc-bin", help="Override the ECC CLI executable")
    parser.add_argument("--tune-worker", help=argparse.SUPPRESS)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--probe-tools", action="store_true", help="Print capabilities and exit")
    output.add_argument("--print-client-config", choices=("claude-code", "codex", "cursor"))
    return parser


def _http_client_config(args: argparse.Namespace) -> str:
    url = f"{args.cloud_url}/api/mcp"
    if args.print_client_config == "codex":
        return "\n".join(
            [
                "[mcp_servers.ecc_cloud]",
                f"url = {json.dumps(url, ensure_ascii=False)}",
                f"bearer_token_env_var = {json.dumps(args.token_env, ensure_ascii=False)}",
            ]
        )
    config = {
        "type": "http",
        "url": url,
        "headers": {"Authorization": f"Bearer ${{{args.token_env}}}"},
    }
    return json.dumps({"mcpServers": {"ecc-cloud": config}}, indent=2)


def _client_config(args: argparse.Namespace) -> str:
    env = {}
    if getattr(sys, "frozen", False):
        command = sys.executable
        argv = ["mcp"]
    elif cli := shutil.which("ecc-mcp"):
        command = cli
        argv = []
    else:
        command = sys.executable
        argv = ["-m", "ecc_agent"]
        source = Path(__file__).resolve().parents[1]
        if (source / "pyproject.toml").is_file():
            env["PYTHONPATH"] = str(source)
    argv += [
        "--mode",
        args.mode,
        "--policy",
        args.policy,
        "--max-output-bytes",
        str(args.max_output_bytes),
    ]
    if args.mode == "local":
        argv += ["--project", str(args.project)]
        if args.ecc_bin:
            argv += ["--ecc-bin", shutil.which(args.ecc_bin) or args.ecc_bin]
    else:
        argv += ["--cloud-url", args.cloud_url, "--token-env", args.token_env]
    config = {"command": command, "args": argv}
    if args.print_client_config == "codex":
        lines = [
            "[mcp_servers.ecc]",
            f"command = {json.dumps(command, ensure_ascii=False)}",
            f"args = {json.dumps(argv, ensure_ascii=False)}",
        ]
        if args.mode == "cloud":
            lines.append(f"env_vars = {json.dumps([args.token_env])}")
        if env:
            lines.append(
                f"env = {{ PYTHONPATH = {json.dumps(env['PYTHONPATH'], ensure_ascii=False)} }}"
            )
        return "\n".join(lines)
    if env:
        config["env"] = env
    return json.dumps({"mcpServers": {"ecc": {"type": "stdio", **config}}}, indent=2)


def _discover(args: argparse.Namespace, *, probe: bool = False):
    resources, prompts = load_playbooks()
    policy = parse_policy(args.policy)
    budget = OutputBudgeter(args.max_output_bytes)
    optional: dict[str, str | None] = (
        discover_optional_tools()
        if args.mode == "local"
        else {
            "ecc_fe": None,
            "chipgeom_probe_cli": None,
        }
    )
    specs = list(CANONICAL_TOOLS)
    if optional["ecc_fe"]:
        specs.append(FE_CHECK)
    if optional["chipgeom_probe_cli"]:
        specs.append(GEOM_PROBE)
    command = resolve_ecc_bin(args.ecc_bin) if args.mode == "local" else ()
    capabilities = {
        "protocol_versions": list(MCP_PROTOCOL_VERSIONS),
        "mode": args.mode,
        "policy": args.policy,
        "ecc_bin": list(command) if command else None,
        "optional_tools": optional,
        "tools": [spec.describe() for spec in specs],
        "playbooks": [{"uri": item.uri, "name": item.name} for item in resources],
    }
    if probe:
        return capabilities, None
    bindings: list[tuple[ToolSpec, ToolHandler]] = []
    if args.mode == "cloud":
        cloud = CloudTools(CloudClient(args.cloud_url, os.environ.get(args.token_env, "")), policy)
        bindings = [(spec, getattr(cloud, spec.name.removeprefix("ecc_"))) for spec in specs]
    else:
        reader = LocalRead(args.project, EccSubprocessRunner(command, Path.cwd()), optional)
        writer = LocalMutate(reader, policy)
        sweep = LocalSweep(writer)

        def local_capabilities(_args: Arguments) -> object:
            if budget.fits_wire_budget(json_text(capabilities)):
                return capabilities
            # tools/list serves the full schemas independently of the tool output budget.
            return {
                **capabilities,
                "tools": [{"name": spec.name, "description": spec.description} for spec in specs],
            }

        local_aliases: dict[str, ToolHandler] = {
            "capabilities": local_capabilities,
            "project_configure": lambda args: project_configure(
                reader.project(args), reader.runner, args
            ),
            "tune_session": LocalTune(writer).call,
            "job_status": reader.workspace_status,
            "fastcheck": lambda args: fastcheck(reader.project(args), args),
            "sweep_create": sweep.sweep_create,
            "sweep_compare": sweep.sweep_compare,
        }
        for spec in specs:
            name = spec.name.removeprefix("ecc_")
            handler = (
                local_aliases.get(name) or getattr(reader, name, None) or getattr(writer, name)
            )
            bindings.append((spec, handler))
    return capabilities, Registry(bindings, resources, prompts, policy, budget)


def run_mcp(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.transport == "http" and (args.mode != "cloud" or not args.print_client_config):
        parser.error("--transport http requires --mode cloud and --print-client-config")
    try:
        if args.max_output_bytes < 1024:
            raise ValueError("--max-output-bytes must be at least 1024")
        if args.mode == "cloud":
            if not args.cloud_url:
                raise ValueError("--cloud-url is required in cloud mode")
            args.cloud_url = validate_cloud_url(args.cloud_url)
        else:
            args.project = args.project.expanduser().resolve()
            if not args.project.is_dir():
                raise ValueError("--project must be an existing directory")
        if args.tune_worker:
            return run_worker(args.project, args.tune_worker, args.ecc_bin)
        if args.print_client_config:
            formatter = _http_client_config if args.transport == "http" else _client_config
            print(formatter(args))
            return 0
        summary, registry = _discover(args, probe=args.probe_tools)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if registry is None:
        print(json.dumps(summary, indent=2))
    else:
        try:
            serve(sys.stdin.buffer, sys.stdout.buffer, Server(registry).dispatch)
        except (KeyboardInterrupt, BrokenPipeError):
            return 0
    return 0


def main() -> int:
    return run_mcp()
