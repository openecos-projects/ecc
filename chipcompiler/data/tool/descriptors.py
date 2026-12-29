"""Built-in flow tool identities and execution policies."""

from chipcompiler.data.tool.model import ToolSpec
from chipcompiler.data.types import ToolName

TOOLS: dict[ToolName, ToolSpec] = {
    ToolName.YOSYS: ToolSpec("yosys"),
    ToolName.ECC: ToolSpec("ecc"),
    ToolName.DREAMPLACE: ToolSpec("ecc_dreamplace", deferred=True),
    ToolName.SIZER: ToolSpec(
        "ecc_sizer",
        deferred=True,
        skip_dependency_check=True,
        closes_db_after_step=True,
    ),
    ToolName.PLACEOPT: ToolSpec(
        "ecc_placeopt",
        deferred=True,
        skip_dependency_check=True,
        closes_db_after_step=True,
    ),
    ToolName.KEPLER_FORMAL: ToolSpec("kepler_formal", skip_dependency_check=True),
    ToolName.KLAYOUT: ToolSpec(
        "klayout_tool",
        deferred=True,
        skip_dependency_check=True,
        closes_db_after_step=True,
    ),
}

FLOW_TOOLS = frozenset(TOOLS)
IMAGE_TOOLS = frozenset({ToolName.KLAYOUT})


def tool_spec(name: object) -> ToolSpec | None:
    try:
        return TOOLS[ToolName(name)]
    except ValueError:
        return None


def checks_dependency(name: object, *, requested: bool = True) -> bool:
    spec = tool_spec(name)
    return requested and not (spec is not None and spec.skip_dependency_check)
