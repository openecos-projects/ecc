"""Flow-config to ledger construction for workspaces.

Turns a creation ``flow_config`` (preset, range, or explicit step
selection, plus an optional declared skip policy) into the initial
``flow.json`` ledger data and the canonical chain entries every consumer
(reconcile, config validation) slices from. Pure computation: no IO.
"""

import os
from collections.abc import Mapping

from chipcompiler.data.step import new_step_directory
from chipcompiler.data.types import (
    StateEnum,
    default_flow_step_category,
)

from ..schema_versions import FLOW_JSON, SUPPORTED_SCHEMA_VERSIONS
from . import selection
from .document import FlowDocument, FlowStepEntry
from .selection import _canonical_rtl2gds_flow_entries, _entries_of
from .selection import _selected_dynamic_flow_step_names as _selected_dynamic_flow_step_names

#: The schema_version written into home/flow.json ledgers.
FLOW_JSON_SCHEMA_VERSION = SUPPORTED_SCHEMA_VERSIONS[FLOW_JSON]


def _flow_entries_for_config(flow_config: dict) -> list[tuple[str, str, str]]:
    """The chain a flow_config selects against.

    A declared non-canonical preset (for example ``defview``) slices its
    own builder's steps; every other config selects from the canonical
    rtl2gds chain.
    """

    preset = flow_config.get("preset")
    klayout_signoff = selection.resolve_klayout_signoff(flow_config)
    if isinstance(preset, str):
        steps = selection.preset_flow(preset, klayout_signoff=klayout_signoff)
        if steps is not None:
            return _entries_of(steps)
    return _canonical_rtl2gds_flow_entries(klayout_signoff=klayout_signoff)


def build_dynamic_flow_data(
    flow_config: dict | None,
    *,
    materials: Mapping[str, object] | None = None,
) -> FlowDocument:
    """Build initial flow.json data from GUI-provided flow_config.

    A non-contiguous explicit selection degrades to the contiguous
    first..last range (with a log note) so flow.json and the [flow] target
    always describe the same steps. A preset-shaped config selects the
    preset's chain, whose first step may be skipped. The config's skip
    policy, optional clock materials, and inserted steps are resolved here:
    skipped steps never enter the ledger, an inserted step follows the step
    it is inserted after, and a selection whose remaining steps lack required
    design data (:func:`~chipcompiler.data.flow.plan.plan_flow`) raises
    ``ValueError``.
    """
    if not isinstance(flow_config, dict) or not flow_config:
        return {}

    from ..workspace.config import flow_range_for_preset, resolve_flow_selection

    entries = _flow_entries_for_config(flow_config)
    start: str | None = None
    end: str | None = None
    if "preset" in flow_config and "start_step" not in flow_config and "steps" not in flow_config:
        # _flow_entries_for_config falls back to the canonical chain.
        flow_range_for_preset(flow_config["preset"])  # raises on unknown presets
    else:
        selected_names, _degraded = resolve_flow_selection(flow_config, entries)
        if not selected_names:
            return {}
        start, end = selected_names[0], selected_names[-1]

    from chipcompiler.data.flow.plan import inserted_chain, plan_flow

    skip = selection.resolve_skip_steps(flow_config, materials=materials)
    lec_engine = selection.resolve_lec_engine(flow_config)
    plan = plan_flow(
        [(name, tool) for name, tool, _state in entries],
        skip_steps=skip,
        inserted=inserted_chain(selection.resolve_insert_steps(flow_config), lec_engine=lec_engine),
        start=start,
        end=end,
    )
    if plan.errors:
        raise ValueError(
            "skip_steps leaves steps without required design data: "
            + "; ".join(violation.message() for violation in plan.errors)
        )
    selected = selection.substitute_lec_engine(
        [(step.name, step.tool, StateEnum.Unstart) for step in plan.steps if step.enabled],
        lec_engine,
    )
    flow_doc: FlowDocument = {
        "schema_version": FLOW_JSON_SCHEMA_VERSION,
        "steps": [
            _flow_step_template(
                str(name),
                str(tool),
                str(state),
                index=index,
            )
            for index, (name, tool, state) in enumerate(selected, start=1)
        ],
    }
    env_run_id = os.environ.get("ECOS_RUN_ID")
    if (
        isinstance(env_run_id, str)
        and 0 < len(env_run_id) <= 256
        and env_run_id == env_run_id.strip()
    ):
        flow_doc["run_id"] = env_run_id
    return flow_doc


def _flow_step_template(name: str, tool: str, state: str, *, index: int | None) -> FlowStepEntry:
    return {
        "name": name,
        "tool": tool,
        "category": default_flow_step_category(name).value,
        "state": state,
        "directory": new_step_directory(name, tool, index=index),
        "runtime": "",
        "peak memory (mb)": 0,
        "info": {},
    }
