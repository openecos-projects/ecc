"""JSON Schema building blocks and policy requirements for MCP tool declarations."""

from dataclasses import dataclass
from typing import Any

from ecc_agent.policy import PolicyTier

STRING = {"type": "string", "minLength": 1}
TEXT = {"type": "string"}
OFFSET = {"type": "integer", "minimum": 0}
STRINGS = {"type": "array", "items": STRING}


def field(schema: dict[str, Any], description: str) -> dict[str, Any]:
    return {**schema, "description": description}


def string(description: str) -> dict[str, Any]:
    return field(STRING, description)


def flag(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


def count(description: str) -> dict[str, Any]:
    return {"type": "integer", "minimum": 1, "description": description}


def coordinates(size: int, description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "number"},
        "minItems": size,
        "maxItems": size,
        "description": description,
    }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    required_policy: PolicyTier = PolicyTier.READ_ONLY

    def policy_for(self, args: dict[str, Any]) -> PolicyTier:
        if self.name == "ecc_macro_manage" and args["action"] != "show":
            return PolicyTier.WORKSPACE_WRITE
        if self.name == "ecc_sim_run" and args.get("action") in ("list", "detail"):
            return PolicyTier.READ_ONLY
        if self.name == "ecc_fe_check" and args.get("action") == "run":
            return PolicyTier.CANDIDATE
        return self.required_policy

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def tool(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    *,
    required: tuple[str, ...] = (),
    policy: PolicyTier = PolicyTier.READ_ONLY,
) -> ToolSpec:
    return ToolSpec(
        "ecc_" + name,
        description,
        {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
        policy,
    )


FASTCHECK_INPUTS = {
    "rtlFiles": field(
        {**STRINGS, "maxItems": 64},
        "Project-relative RTL sources. Omit to check all configured project RTL files.",
    ),
    "topModule": string("Optional top module name override."),
    "engines": field(
        {"type": "array", "items": {"enum": ["slang", "verilator"]}, "minItems": 1, "maxItems": 2},
        "Defaults to available engines among slang and verilator.",
    ),
    "overrides": field(
        {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "properties": {"path": STRING, "content": TEXT},
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
        "Unsaved file contents for pre-apply checks without writing to the project.",
    ),
}
