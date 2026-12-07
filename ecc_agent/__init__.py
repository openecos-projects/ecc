"""Headless ECC tools over MCP."""

from collections.abc import Sequence

__all__ = ["run_mcp", "MCP_PROTOCOL_VERSIONS"]

MCP_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def run_mcp(argv: Sequence[str] | None = None) -> int:
    from .main import run_mcp as run

    return run(argv)
