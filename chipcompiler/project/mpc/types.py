"""Contract identifiers and boundaries shared by the MPC adapters."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


class MpcInitOptions(Protocol):
    """Read-only initialization fields consumed by the MPC adapters."""

    @property
    def name(self) -> str: ...

    @property
    def mpc_resource_id(self) -> str | None: ...

    @property
    def mpc_display_name(self) -> str | None: ...

    @property
    def mpc_version(self) -> str | None: ...

    @property
    def mpc_root(self) -> str | None: ...

    @property
    def mpc_design_index(self) -> int | None: ...

    @property
    def mpc_contract_version(self) -> str | None: ...

    @property
    def mpc_interface(self) -> str | None: ...

    @property
    def mpc_uid(self) -> str | None: ...

    @property
    def mpc_cell(self) -> str | None: ...

    @property
    def mpc_macro_json(self) -> str | None: ...


LEGACY_SPEC_CONTRACT_VERSION = "legacy_spec_v0"
MPC66_V1_CONTRACT_VERSION = "mpc66_v1"
MPC66_V1_INTERFACE = "mpc66-v1"
LEGACY_SPEC_REL_PATH = "spec/spec.json.in"
MPC66_V1_MACRO_JSON_REL_PATH = "macro.json"
MPC66_V1_PORTS = (
    ("clock", "input", 1),
    ("reset", "input", 1),
    ("io_in", "input", 66),
    ("io_out", "output", 66),
    ("io_oe", "output", 66),
)


@dataclass(frozen=True)
class MpcValidationIssue:
    code: str
    path: str
    details: dict[str, object] = field(default_factory=dict)


class MpcInitError(ValueError):
    def __init__(self, code: str, message: str, path: str | Path):
        super().__init__(message)
        self.code = code
        self.path = str(path)


class MpcAdapter(Protocol):
    @property
    def contract_version(self) -> str: ...

    def detect_manifest(self, source: Mapping[str, object]) -> bool: ...

    def load_init_record(self, command_input: MpcInitOptions) -> dict[str, object]: ...

    def validate_manifest(self, source: Mapping[str, object]) -> None: ...

    def validate_workspace_spec(
        self, source: Mapping[str, object], binding: object
    ) -> list[MpcValidationIssue]: ...


def nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def valid_resource_id(value: object) -> bool:
    return isinstance(value, str) and value.strip().startswith("mpc:") and len(value.strip()) > 4


def validate_workspace_fields(
    source: Mapping[str, object], required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> list[MpcValidationIssue]:
    issues = [
        MpcValidationIssue("unknown_field", "/mpc/" + key.replace("~", "~0").replace("/", "~1"))
        for key in source.keys() - set(required) - set(optional)
    ]
    issues.extend(
        MpcValidationIssue("required", f"/mpc/{key}")
        for key in required
        if not nonempty_string(source.get(key))
    )
    return issues
