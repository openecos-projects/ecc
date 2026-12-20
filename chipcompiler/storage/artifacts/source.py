"""Pin a verified generation while reading an accepted upstream response."""

from contextlib import ExitStack
from pathlib import Path

from chipcompiler.data.handshake.messages import StepResponse, UpstreamResponse
from chipcompiler.data.step import STEP_DIRECTORIES, unindexed_step_directory
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.artifacts.handshake import load_verified_response
from chipcompiler.storage.generation.store import PinnedStepSnapshot, pin_step_generation

DIRECTORY_STEPS = {directory: str(step) for step, directory in STEP_DIRECTORIES.items()}


def pin_accepted_source(
    root: Path,
    link: UpstreamResponse,
    pins: ExitStack,
) -> tuple[PinnedStepSnapshot, StepResponse]:
    """Hold the accepted head until the caller finishes consuming its files."""
    directory = root / link.step_directory
    expected = DIRECTORY_STEPS.get(unindexed_step_directory(link.step_directory), "step")
    snapshot = pins.enter_context(pin_step_generation(directory, expected))
    head = snapshot.head
    if (
        head is not None
        and head.active_generation_id == link.attempt_id
        and (not link.manifest_sha256 or head.manifest_sha256 == link.manifest_sha256)
    ):
        response = load_verified_response(
            directory,
            expected_step=head.step_id,
            expected_attempt_id=head.active_generation_id,
            expected_manifest_sha256=head.manifest_sha256,
            require_success=True,
            require_committed=True,
        )
        if response is not None:
            return snapshot, response
    raise WorkspaceError(
        "artifact.corrupt_or_stale",
        f"Unverified design source {directory}@{link.attempt_id}",
        category="concurrency",
    )
