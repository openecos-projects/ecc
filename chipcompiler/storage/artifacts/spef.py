"""Read the published set of corners, including mixed-format workspaces."""

from pathlib import Path

from chipcompiler.data.artifacts.spef import find_spef_files


def published_spefs(directory: Path) -> list[Path]:
    """Use the verified successful response to disambiguate mixed-format workspaces (F17)."""
    from chipcompiler.data.handshake.messages import ResponseStatus
    from chipcompiler.data.types import AnalysisData
    from chipcompiler.storage.artifacts.handshake import load_verified_response

    try:
        return find_spef_files(directory)
    except ValueError:
        response = load_verified_response(directory.parent, require_success=True)
        if response is None or response.status != ResponseStatus.SUCCESS:
            raise
        accepted = response.outputs.get(AnalysisData.PARASITICS)
        if not accepted:
            raise
        return find_spef_files(directory, accepted=accepted)
