"""Adapter for the five-port MPC66 user macro interface."""

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from .types import (
    MPC66_V1_CONTRACT_VERSION,
    MPC66_V1_INTERFACE,
    MPC66_V1_MACRO_JSON_REL_PATH,
    MpcInitError,
    MpcValidationIssue,
    nonempty_string,
    valid_resource_id,
    validate_workspace_fields,
)

if TYPE_CHECKING:
    from chipcompiler.cli.core.inputs import InitInput

_MAX_MACRO_BYTES = 1024 * 1024
_CELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


class Mpc66V1Adapter:
    contract_version = MPC66_V1_CONTRACT_VERSION

    def detect_manifest(self, source: Mapping[str, object]) -> bool:
        if "contract_version" in source:
            return source["contract_version"] == self.contract_version
        return source.get("interface_name") == MPC66_V1_INTERFACE and "spec_path" not in source

    def load_init_record(self, command_input: "InitInput") -> dict[str, object]:
        record: dict[str, object] = {
            "contract_version": self.contract_version,
            "interface_name": MPC66_V1_INTERFACE,
            "resource_id": "mpc:mpc-user-kit",
            "display_name": "MPC66 User Kit",
            "installed_version": "v1",
        }
        for field, value in (
            ("interface_name", command_input.mpc_interface),
            ("resource_id", command_input.mpc_resource_id),
            ("display_name", command_input.mpc_display_name),
            ("installed_version", command_input.mpc_version),
            ("uid", command_input.mpc_uid),
            ("cell_name", command_input.mpc_cell),
        ):
            if value is not None:
                if field in ("resource_id", "display_name", "installed_version"):
                    value = value.strip()
                record[field] = value

        path = command_input.mpc_macro_json or command_input.mpc_root or command_input.name
        try:
            root = _resolve_root(command_input.mpc_root)
            if root is not None:
                record["path"] = str(root)
            macro = _select_macro(command_input.mpc_macro_json, root)
            if macro is not None:
                path = str(macro)
                record["macro_path"] = str(_merge_macro_metadata(macro, root, record))
            self.validate_manifest(record)
        except (OSError, RuntimeError, ValueError) as exc:
            raise MpcInitError("mpc_invalid", str(exc), path) from exc
        return record

    def validate_manifest(self, source: Mapping[str, object]) -> None:
        if source.get("interface_name") != MPC66_V1_INTERFACE:
            raise ValueError(f"mpc.interface_name must be {MPC66_V1_INTERFACE}")
        if not valid_resource_id(source.get("resource_id")):
            raise ValueError("mpc.resource_id must be an MPC id")
        for key in ("display_name", "installed_version"):
            if not nonempty_string(source.get(key)):
                raise ValueError(f"mpc.{key} is required")
        for key in ("path", "macro_path"):
            if key in source and (not nonempty_string(source[key]) or "\0" in str(source[key])):
                raise ValueError(f"mpc.{key} must be a non-empty path")
        if "uid" in source and not nonempty_string(source["uid"]):
            raise ValueError("mpc.uid must be a non-empty string")
        if "cell_name" in source and not _valid_cell(source["cell_name"]):
            raise ValueError("mpc.cell_name must be a valid Verilog identifier")
        if "core_template" in source and not isinstance(source["core_template"], dict):
            raise ValueError("mpc.core_template must be an object")
        if "path" in source and "macro_path" in source:
            try:
                root = Path(str(source["path"])).expanduser().resolve()
                macro = (root / str(source["macro_path"])).resolve()
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError("mpc.macro_path cannot be resolved") from exc
            if macro == root or not macro.is_relative_to(root):
                raise ValueError("mpc.macro_path escapes its root")

    def validate_workspace_spec(
        self, source: Mapping[str, object], binding: object
    ) -> list[MpcValidationIssue]:
        issues = validate_workspace_fields(
            source,
            ("resourceId", "version"),
            ("contractVersion", "interfaceName", "uid", "cellName", "designId"),
        )
        for key, expected in (
            ("contractVersion", self.contract_version),
            ("interfaceName", MPC66_V1_INTERFACE),
        ):
            if key in source and source[key] != expected:
                issues.append(MpcValidationIssue("invalid_value", f"/mpc/{key}"))
        for key in ("uid", "designId"):
            if key in source and not nonempty_string(source[key]):
                issues.append(MpcValidationIssue("invalid_value", f"/mpc/{key}"))
        if "cellName" in source and not _valid_cell(source["cellName"]):
            issues.append(MpcValidationIssue("invalid_value", "/mpc/cellName"))
        if binding is not None:
            if not isinstance(binding, dict):
                issues.append(
                    MpcValidationIssue("invalid_type", "/bindings/mpc", {"expected": "object"})
                )
            elif "template" in binding and not isinstance(binding["template"], dict):
                issues.append(
                    MpcValidationIssue(
                        "invalid_type", "/bindings/mpc/template", {"expected": "object"}
                    )
                )
        return issues


def _valid_cell(value: object) -> bool:
    return isinstance(value, str) and _CELL_NAME.fullmatch(value) is not None


def _resolve_root(root: str | None) -> Path | None:
    if root is None:
        return None
    if not root.strip():
        raise ValueError("MPC root is not a directory")
    resolved = Path(root).expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("MPC root is not a directory")
    return resolved


def _select_macro(explicit: str | None, root: Path | None) -> Path | None:
    if explicit is not None:
        if not explicit.strip():
            raise ValueError("MPC macro JSON path is empty")
        path = Path(explicit).expanduser()
        return root / path if root is not None else path
    if root is not None:
        for name in (MPC66_V1_MACRO_JSON_REL_PATH, f"{MPC66_V1_MACRO_JSON_REL_PATH}.in"):
            path = root / name
            if path.is_symlink() or path.exists():
                return path
    return None


def _merge_macro_metadata(path: Path, root: Path | None, record: dict[str, object]) -> Path:
    boundary = root if root is not None else path.parent.resolve()
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(boundary):
        raise ValueError("MPC macro JSON path escapes its root")
    if not resolved.is_file():
        raise ValueError("MPC macro JSON path must reference a file")
    with resolved.open("rb") as handle:
        data = handle.read(_MAX_MACRO_BYTES + 1)
    if len(data) > _MAX_MACRO_BYTES:
        raise ValueError("MPC macro JSON is too large")
    macro = json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant)
    if not isinstance(macro, dict):
        raise ValueError("MPC macro JSON must contain an object")
    if "cell" in macro and "top" in macro and macro["cell"] != macro["top"]:
        raise ValueError("MPC macro JSON cell and top must match")
    cell_key = "cell" if "cell" in macro else "top"
    if cell_key in macro and not nonempty_string(macro[cell_key]):
        raise ValueError(f"MPC macro JSON {cell_key} must be a non-empty string")
    for key, field in (("interface", "interface_name"), ("uid", "uid"), (cell_key, "cell_name")):
        if key not in macro:
            continue
        if field in record and record[field] != macro[key]:
            raise ValueError(f"MPC macro JSON {key} does not match")
        record[field] = macro[key]
    return resolved


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid MPC macro JSON constant: {value}")
