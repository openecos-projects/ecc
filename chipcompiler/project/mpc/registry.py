"""Select an MPC adapter at each project input boundary."""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .legacy_spec import LegacySpecV0Adapter
from .mpc66_v1 import Mpc66V1Adapter
from .types import MPC66_V1_INTERFACE, MpcAdapter, MpcInitError

if TYPE_CHECKING:
    from chipcompiler.cli.core.inputs import InitInput

_LEGACY: MpcAdapter = LegacySpecV0Adapter()
_MPC66: MpcAdapter = Mpc66V1Adapter()


def resolve_manifest_mpc_adapter(source: Mapping[str, object]) -> MpcAdapter:
    for adapter in (_MPC66, _LEGACY):
        if adapter.detect_manifest(source):
            return adapter
    raise ValueError("mpc.contract_version is unsupported")


def resolve_init_mpc_adapter(command_input: "InitInput") -> MpcAdapter | None:
    version = command_input.mpc_contract_version
    if version not in (None, _LEGACY.contract_version, _MPC66.contract_version):
        raise MpcInitError("mpc_invalid", "Unsupported MPC contract version", command_input.name)

    mpc66_options = (
        command_input.mpc_interface,
        command_input.mpc_uid,
        command_input.mpc_cell,
        command_input.mpc_macro_json,
    )
    has_mpc66_options = any(value is not None for value in mpc66_options)
    if has_mpc66_options or version == _MPC66.contract_version:
        if command_input.mpc_design_index is not None or version == _LEGACY.contract_version:
            raise MpcInitError(
                "mpc_invalid", "Cannot mix legacy and MPC66 options", command_input.name
            )
        if command_input.mpc_interface is None and version is None:
            raise MpcInitError(
                "mpc_invalid",
                "MPC66 options require --mpc-interface or --mpc-contract-version",
                command_input.name,
            )
        return _MPC66
    legacy_options = (
        version,
        command_input.mpc_resource_id,
        command_input.mpc_display_name,
        command_input.mpc_version,
        command_input.mpc_root,
        command_input.mpc_design_index,
    )
    return _LEGACY if any(value is not None for value in legacy_options) else None


def resolve_workspace_mpc_adapter(source: Mapping[str, object]) -> MpcAdapter:
    if (
        source.get("contractVersion") == _MPC66.contract_version
        or source.get("interfaceName") == MPC66_V1_INTERFACE
    ):
        return _MPC66
    return _LEGACY


def load_init_mpc(command_input: "InitInput") -> dict[str, object] | None:
    adapter = resolve_init_mpc_adapter(command_input)
    return adapter.load_init_record(command_input) if adapter is not None else None


def validate_manifest_mpc(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or not value:
        raise ValueError("mpc must be an object or null")
    resolve_manifest_mpc_adapter(value).validate_manifest(value)
