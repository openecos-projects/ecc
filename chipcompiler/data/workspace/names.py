"""Validation of managed workspace names."""

import os

# A path component holds 255 bytes on the usual file systems; the lock and
# staging files created beside a workspace add a prefix and a suffix to its name.
MAX_WORKSPACE_NAME_BYTES = 200


def _workspace_name_too_long(workspace_name: str) -> bool:
    return len(os.fsencode(workspace_name)) > MAX_WORKSPACE_NAME_BYTES


def invalid_workspace_name(workspace_name: str) -> bool:
    return (
        not workspace_name
        or os.path.isabs(workspace_name)
        or "/" in workspace_name
        or (os.sep != "/" and os.sep in workspace_name)
        or workspace_name in (".", "..")
        or _workspace_name_too_long(workspace_name)
    )


def invalid_workspace_reason(workspace_name: str) -> str:
    """Why :func:`invalid_workspace_name` refuses *workspace_name*."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return (
            f"workspace name is {len(os.fsencode(workspace_name))} bytes long; "
            f"at most {MAX_WORKSPACE_NAME_BYTES} are allowed"
        )
    return "workspace must be a single path segment inside the project"


def invalid_workspace_selection(workspace_name: str) -> str:
    """The selection error (``kind: reason``) for a name the selector refuses."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return f"invalid_workspace: {invalid_workspace_reason(workspace_name)}"
    return f"invalid_workspace: {workspace_name!r} is not a single workspace name"
