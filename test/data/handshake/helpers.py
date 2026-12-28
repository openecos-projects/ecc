"""Requests and published upstream responses for handshake tests."""

from collections.abc import Mapping
from pathlib import Path

from chipcompiler.data import StepEnum
from chipcompiler.data.flow.plan import preset_chain
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_response,
)
from chipcompiler.data.step import unindexed_step_directory
from chipcompiler.data.types import DesignData, DesignState

_LEGALIZED = frozenset(
    {
        DesignState.NETLIST,
        DesignState.FLOORPLAN,
        DesignState.PDN,
        DesignState.PLACED,
        DesignState.LEGAL,
    }
)


def _request(
    workspace: Path, step: str, upstream, design_source: UpstreamResponse | None = None
) -> StepRequest:
    tool = dict(preset_chain("rtl2gds"))[step]
    return StepRequest(
        workspace_directory=workspace,
        step=step,
        tool=tool,
        step_directory=f"{step}_{tool}",
        attempt_id=f"attempt-{step}",
        inputs=StepInputs(),
        design_source=design_source,
        upstream=upstream,
        final_step=False,
        layout_image=False,
    )


def _publish_placement(workspace: Path) -> None:
    write_response(
        workspace / "placement_placeopt",
        StepResponse(
            step="placement",
            tool="placeopt",
            attempt_id="attempt-placement",
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(),
            design_states=_LEGALIZED,
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )


def _route_request(workspace: Path, attempt_id: str | None) -> StepRequest:
    """Routing that reads the legalized design; no CTS step ran before it."""
    placement = UpstreamResponse("placement_placeopt", attempt_id)
    return _request(
        workspace,
        StepEnum.ROUTING.value,
        {DesignState.LEGAL: placement},
        design_source=placement,
    )


def answer(
    workspace: Path,
    directory: str,
    attempt_id: str,
    source: tuple[str, str | None] | None = None,
    *,
    upstream: Mapping[DesignData, tuple[str, str | None]] | None = None,
    status: ResponseStatus = ResponseStatus.SUCCESS,
) -> None:
    """Publish the response of the step in *directory* (``[NN_]<step>_<tool>``).

    *source* and each *upstream* link are ``(step directory, attempt id)``.
    """
    step, _separator, tool = unindexed_step_directory(directory).partition("_")
    write_response(
        workspace / directory,
        StepResponse(
            step=step,
            tool=tool,
            attempt_id=attempt_id,
            status=status,
            design=DesignFiles(),
            design_states=frozenset(),
            outputs={},
            design_source=None if source is None else UpstreamResponse(*source),
            upstream={item: UpstreamResponse(*link) for item, link in (upstream or {}).items()},
            warnings=frozenset(),
        ),
    )
