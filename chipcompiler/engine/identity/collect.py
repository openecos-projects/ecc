"""Optional start-of-run evidence. Probes have no authority over the flow."""

import logging
from typing import Any

logger = logging.getLogger(__name__)


def collect_identities(workspace: Any, tools: set[str]) -> dict[str, object]:
    facts: dict[str, object] = {}
    try:
        from chipcompiler.engine.identity.tools import native_identities

        native = native_identities(workspace, tools)
        if native:
            facts.update(tools=native, tool_identity_schema=1)
    except Exception:
        # A probe failure must not decide whether a physical step may run.
        logger.warning("Native build evidence unavailable for this run")
    try:
        from chipcompiler.engine.identity.process import process_identities

        process = process_identities(workspace)
        if process:
            facts["process_identity"] = process
    except Exception:
        logger.warning("PDK or timing model evidence unavailable for this run")
    return facts
