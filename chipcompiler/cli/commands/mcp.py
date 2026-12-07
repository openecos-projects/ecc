"""Stdio MCP entry point for the ECC CLI."""

import typer


def register_mcp_command(app: typer.Typer) -> None:
    app.command(
        "mcp",
        help="Serve ECC tools and playbooks over MCP stdio",
        add_help_option=False,
        context_settings={
            "allow_extra_args": True,
            "ignore_unknown_options": True,
            "allow_interspersed_args": False,
        },
    )(mcp_cmd)


def mcp_cmd(ctx: typer.Context) -> None:
    from ecc_agent.main import run_mcp

    raise typer.Exit(run_mcp(ctx.args))
