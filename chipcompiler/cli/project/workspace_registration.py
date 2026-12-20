"""Compatibility exports for the original Python API."""

from chipcompiler.project.registration import (
    ExistingWorkspaceMetadata,
    WorkspaceRegistrationError,
    _inspect_and_register,
    import_managed_workspace,
    inspect_existing_workspace,
    is_ecc_workspace_directory,
    register_existing_workspace,
)

__all__ = [
    "ExistingWorkspaceMetadata",
    "WorkspaceRegistrationError",
    "_inspect_and_register",
    "import_managed_workspace",
    "inspect_existing_workspace",
    "is_ecc_workspace_directory",
    "register_existing_workspace",
]
