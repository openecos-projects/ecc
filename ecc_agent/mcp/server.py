"""The MCP discovery, invocation, and initialization lifecycle."""

from typing import Any

from ecc_agent import MCP_PROTOCOL_VERSIONS

from .protocol import RpcError
from .registry import Registry


def _string(params: dict[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str):
        raise RpcError(-32602, f"{name} must be a string")
    return value


class Server:
    def __init__(self, registry: Registry):
        self.registry = registry
        self.initialized = False

    def dispatch(self, method: str, params: dict[str, Any]) -> object:
        registry = self.registry
        match method:
            case "initialize":
                version = _string(params, "protocolVersion")
                self.initialized = True
                return {
                    "protocolVersion": (
                        version if version in MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSIONS[0]
                    ),
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "ecc-mcp", "version": "1.0.0"},
                }
            case "notifications/initialized" | "ping":
                return {}
        if not self.initialized:
            raise RpcError(-32600, "Server is not initialized")
        match method:
            case "tools/list":
                return {"tools": [spec.describe() for spec, _ in registry.tools.values()]}
            case "tools/call":
                args = params.get("arguments", {})
                if not isinstance(args, dict):
                    raise RpcError(-32602, "arguments must be an object")
                return registry.call(_string(params, "name"), args)
            case "resources/list":
                return {
                    "resources": [
                        {"uri": item.uri, "name": item.name, "mimeType": item.mime_type}
                        for item in registry.resources.values()
                    ]
                }
            case "resources/read":
                return registry.read(_string(params, "uri"))
            case "prompts/list":
                return {
                    "prompts": [
                        {"name": item.name, "description": item.description}
                        for item in registry.prompts.values()
                    ]
                }
            case "prompts/get":
                prompt = registry.prompts.get(_string(params, "name"))
                if prompt is None or params.get("arguments"):
                    raise RpcError(-32602, "Unknown prompt or unexpected arguments")
                return {
                    "description": prompt.description,
                    "messages": [
                        {"role": "user", "content": {"type": "text", "text": prompt.text}}
                    ],
                }
            case _:
                raise RpcError(-32601, "Method not found")
