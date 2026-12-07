"""Advertise MCP capabilities and enforce tool policy at the dispatch boundary."""

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ecc_agent.policy import OutputBudgeter, PolicyTier
from ecc_agent.tools.schema import ToolSpec

from .protocol import RpcError

Arguments = dict[str, Any]
ToolHandler = Callable[[Arguments], object]


@dataclass(frozen=True)
class ResourceSpec:
    uri: str
    name: str
    text: str
    mime_type: str = "text/markdown"


@dataclass(frozen=True)
class PromptSpec:
    name: str
    description: str
    text: str


class ToolError(ValueError):
    """A failed tool operation whose message is suitable for the MCP client."""


def _validate_value(name: str, value: Any, schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    valid = True
    if "enum" in schema:
        valid = value in schema["enum"]
    elif kind == "string":
        valid = isinstance(value, str) and len(value) >= schema.get("minLength", 0)
        if valid:
            valid = "\0" not in value and all(not 0xD800 <= ord(char) <= 0xDFFF for char in value)
    elif kind == "boolean":
        valid = type(value) is bool
    elif kind == "integer":
        valid = type(value) is int and value >= schema.get("minimum", 0)
    elif kind == "number":
        valid = type(value) is int or (type(value) is float and math.isfinite(value))
    elif kind == "array":
        valid = isinstance(value, list) and (
            schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value))
        )
        if valid:
            for item in value:
                _validate_value(name, item, schema["items"])
    if not valid:
        raise RpcError(-32602, f"Invalid argument: {name}")


class Registry:
    def __init__(
        self,
        tools: Iterable[tuple[ToolSpec, ToolHandler]],
        resources: Iterable[ResourceSpec],
        prompts: Iterable[PromptSpec],
        policy: PolicyTier,
        budget: OutputBudgeter,
    ):
        self.tools = {spec.name: (spec, handler) for spec, handler in tools}
        self.resources = {spec.uri: spec for spec in resources}
        self.prompts = {spec.name: spec for spec in prompts}
        self.policy = policy
        self.budget = budget

    def call(self, name: str, args: Arguments) -> dict[str, object]:
        if name not in self.tools:
            raise RpcError(-32602, "Unknown tool")
        spec, handler = self.tools[name]
        properties = spec.input_schema["properties"]
        missing = spec.input_schema["required"]
        if any(key not in args for key in missing) or args.keys() - properties.keys():
            raise RpcError(-32602, "Tool arguments do not match the input schema")
        for key, value in args.items():
            _validate_value(key, value, properties[key])
        try:
            required = spec.policy_for(args)
            if self.policy < required:
                policy_name = required.name.lower().replace("_", "-")
                raise ToolError(f"{name} requires the {policy_name} policy")
            result = handler(args)
        except (ToolError, OSError, ValueError) as exc:
            return self._content({"error": str(exc)}, is_error=True)
        return self._content(result)

    def _content(self, value: object, *, is_error: bool = False) -> dict[str, object]:
        return {
            "content": [{"type": "text", "text": self.budget.encode(value)}],
            "isError": is_error,
        }

    def read(self, uri: str) -> dict[str, object]:
        if uri not in self.resources:
            raise RpcError(-32602, "Unknown resource")
        spec = self.resources[uri]
        encoded = self.budget.encode(spec.text)
        if encoded.startswith('"'):
            return {"contents": [{"uri": uri, "mimeType": spec.mime_type, "text": spec.text}]}
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": encoded}]}
