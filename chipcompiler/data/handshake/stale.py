"""Steps whose outputs were built from upstream runs that are no longer current.

A step's response records the upstream runs it accepted: the step whose design
it read and the step that provided each design data item it needs. When one of
those upstream steps runs again, its response carries a new attempt id, and a
step built on the older run is stale; so is any step that accepted a stale
step's outputs. Stale steps are reported, never rerun automatically:
``ecc run --from`` reruns them.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.handshake.files import load_verified_response
from chipcompiler.data.handshake.messages import StepResponse, UpstreamResponse


@dataclass(frozen=True, slots=True)
class ChangedInput:
    """An upstream run a step accepted that is no longer the upstream's current run."""

    step_directory: str
    accepted_attempt_id: str
    #: The upstream step's current successful attempt; None when it has none.
    current_attempt_id: str | None


@dataclass(frozen=True, slots=True)
class StaleStep:
    step: str
    step_directory: str
    #: Accepted upstream runs that were replaced or failed since.
    changed_inputs: tuple[ChangedInput, ...]
    #: Accepted upstream steps that are stale themselves.
    stale_upstream: tuple[str, ...]


def stale_steps(
    workspace_directory: Path, step_directories: Sequence[str]
) -> tuple[StaleStep, ...]:
    """The stale steps among *step_directories*, which are given in flow order.

    Only steps with a successful response are checked: a step that has not run,
    or whose last run failed, has no outputs to be stale. Links that carry no
    attempt id name steps that had not answered when the step ran; nothing was
    read from them, so they never count as changed.
    """
    stale: dict[str, StaleStep] = {}
    for directory in step_directories:
        response = _current_response(workspace_directory / directory)
        if response is None:
            continue
        changed: list[ChangedInput] = []
        stale_upstream: list[str] = []
        for link in _accepted_links(response):
            if link.step_directory in stale:
                stale_upstream.append(link.step_directory)
            if link.attempt_id is None:
                continue
            current = _current_response(
                workspace_directory / link.step_directory,
                require_committed=link.require_committed,
            )
            current_attempt_id = None if current is None else current.attempt_id
            digest_ok = True
            if current is not None and link.manifest_sha256 is not None:
                matched = load_verified_response(
                    workspace_directory / link.step_directory,
                    expected_attempt_id=link.attempt_id,
                    expected_manifest_sha256=link.manifest_sha256,
                    require_success=True,
                    require_committed=True,
                )
                digest_ok = matched is not None
            if current_attempt_id != link.attempt_id or not digest_ok:
                changed.append(
                    ChangedInput(link.step_directory, link.attempt_id, current_attempt_id)
                )
        if changed or stale_upstream:
            stale[directory] = StaleStep(
                response.step, directory, tuple(changed), tuple(dict.fromkeys(stale_upstream))
            )
    return tuple(stale.values())


def _current_response(
    step_directory: Path, *, require_committed: bool = False
) -> StepResponse | None:
    """The step's successful verified response; None when absent or corrupt."""
    return load_verified_response(
        step_directory, require_success=True, require_committed=require_committed
    )


def _accepted_links(response: StepResponse) -> tuple[UpstreamResponse, ...]:
    links = [] if response.design_source is None else [response.design_source]
    links.extend(response.upstream.values())
    return tuple(dict.fromkeys(links))
