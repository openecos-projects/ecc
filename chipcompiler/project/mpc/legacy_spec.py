"""Adapter for resource kits that carry a legacy design catalog."""

import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from .types import (
    LEGACY_SPEC_CONTRACT_VERSION,
    LEGACY_SPEC_REL_PATH,
    MPC66_V1_INTERFACE,
    MpcInitError,
    MpcValidationIssue,
    nonempty_string,
    valid_resource_id,
    validate_workspace_fields,
)

if TYPE_CHECKING:
    from chipcompiler.cli.core.inputs import InitInput

_MAX_MPC_SPEC_BYTES = 16 * 1024 * 1024


class LegacySpecV0Adapter:
    contract_version = LEGACY_SPEC_CONTRACT_VERSION

    def detect_manifest(self, source: Mapping[str, object]) -> bool:
        if "contract_version" in source:
            return source["contract_version"] == self.contract_version
        return source.get("interface_name") != MPC66_V1_INTERFACE or "spec_path" in source

    def load_init_record(self, command_input: "InitInput") -> dict[str, object]:
        values = (
            command_input.mpc_resource_id,
            command_input.mpc_display_name,
            command_input.mpc_version,
            command_input.mpc_root,
            command_input.mpc_design_index,
        )
        if any(value is None for value in values):
            raise MpcInitError(
                "mpc_options_incomplete",
                "All MPC options must be provided together",
                command_input.name,
            )
        resource_id = str(command_input.mpc_resource_id).strip()
        display_name = str(command_input.mpc_display_name).strip()
        version = str(command_input.mpc_version).strip()
        if (
            not resource_id.startswith("mpc:")
            or resource_id == "mpc:"
            or not display_name
            or not version
        ):
            raise MpcInitError("mpc_invalid", "Invalid MPC identity", command_input.mpc_root or "")
        try:
            root = Path(str(command_input.mpc_root)).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise MpcInitError("mpc_invalid", str(exc), str(command_input.mpc_root)) from exc
        if not root.is_dir():
            raise MpcInitError("mpc_invalid", "MPC root is not a directory", root)
        spec_path = root / LEGACY_SPEC_REL_PATH
        try:
            spec_path = spec_path.resolve(strict=True)
            if spec_path.parent.parent != root or not spec_path.is_file():
                raise MpcInitError("mpc_invalid", "MPC spec path escapes its root", spec_path)
            if spec_path.stat().st_size > _MAX_MPC_SPEC_BYTES:
                raise MpcInitError("mpc_invalid", "MPC spec is too large", spec_path)
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except MpcInitError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise MpcInitError("mpc_invalid", f"Invalid MPC spec: {exc}", spec_path) from exc
        if not isinstance(spec, dict) or not isinstance(spec.get("designs"), list):
            raise MpcInitError("mpc_invalid", "MPC spec must contain a designs array", spec_path)
        designs = spec["designs"]
        declared_count = spec.get("number")
        if declared_count is not None and (
            isinstance(declared_count, bool)
            or not isinstance(declared_count, int)
            or declared_count != len(designs)
        ):
            raise MpcInitError("mpc_invalid", "MPC design count does not match", spec_path)
        for key, expected in (("resource_id", resource_id), ("version", version)):
            if key in spec and spec[key] != expected:
                raise MpcInitError("mpc_invalid", f"MPC spec {key} does not match", spec_path)
        if command_input.mpc_design_index is None:
            raise MpcInitError("mpc_invalid", "MPC design index is required", spec_path)
        index = command_input.mpc_design_index
        if (
            isinstance(index, bool)
            or not 0 <= index < len(designs)
            or not isinstance(designs[index], dict)
        ):
            raise MpcInitError("mpc_invalid", "MPC design index is invalid", spec_path)
        design = designs[index]
        core_template = design.get("core_template")
        if not isinstance(core_template, dict):
            raise MpcInitError("mpc_invalid", "MPC design has no core_template object", spec_path)
        design_name = design.get("design_name")
        if not isinstance(design_name, str) or not design_name.strip():
            design_name = f"Design {index + 1}"
        design_snapshot: dict[str, object] = {"index": index, "design_name": design_name}
        directory = design.get("directory")
        if isinstance(directory, str) and directory.strip():
            design_snapshot["directory"] = directory
        return {
            "contract_version": self.contract_version,
            "resource_id": resource_id,
            "display_name": display_name,
            "installed_version": version,
            "path": str(root),
            "spec_path": str(spec_path),
            "design": design_snapshot,
            "core_template": deepcopy(core_template),
        }

    def validate_manifest(self, source: Mapping[str, object]) -> None:
        if not valid_resource_id(source.get("resource_id")):
            raise ValueError("mpc.resource_id must be an MPC id")
        for field_name in ("display_name", "installed_version", "path", "spec_path"):
            if not nonempty_string(source.get(field_name)):
                raise ValueError(f"mpc.{field_name} is required")
        mpc_path = str(source["path"]).rstrip("/")
        if source["spec_path"] != f"{mpc_path}/{LEGACY_SPEC_REL_PATH}":
            raise ValueError("mpc.spec_path must reference spec/spec.json.in")
        design = source.get("design")
        index = design.get("index") if isinstance(design, dict) else None
        if (
            not isinstance(design, dict)
            or isinstance(index, bool)  # a JSON boolean is not an index (True == 1 in Python)
            or not isinstance(index, (int, float))
            # The GUI accepts integral numbers (0.0). is_integer() applies to
            # floats only: float(huge_int) raises OverflowError, and ints are
            # integral by construction.
            or (isinstance(index, float) and not index.is_integer())
            or index < 0
            or not nonempty_string(design.get("design_name"))
        ):
            raise ValueError("mpc.design requires a non-negative index and design_name")
        if not isinstance(source.get("core_template"), dict):
            raise ValueError("mpc.core_template must be an object")

    def validate_workspace_spec(
        self, source: Mapping[str, object], binding: object
    ) -> list[MpcValidationIssue]:
        issues = validate_workspace_fields(source, ("resourceId", "version", "designId"))
        if not isinstance(binding, dict):
            issues.append(
                MpcValidationIssue("invalid_type", "/bindings/mpc", {"expected": "object"})
            )
            binding = {}
        if not isinstance(binding.get("template"), dict):
            issues.append(MpcValidationIssue("mpc_binding_missing", "/bindings/mpc/template"))
        return issues
