import json

import pytest

from chipcompiler.cli.core.inputs import InitInput, OutputOptions
from chipcompiler.project.mpc import (
    LEGACY_SPEC_CONTRACT_VERSION,
    MPC66_V1_CONTRACT_VERSION,
    MpcInitError,
    load_init_mpc,
    resolve_init_mpc_adapter,
    resolve_manifest_mpc_adapter,
    validate_manifest_mpc,
)


def _init(**options):
    return InitInput(name="project", output=OutputOptions(), **options)


def _mpc66(**options):
    return _init(mpc_interface="mpc66-v1", **options)


def _legacy(root, **options):
    return _init(
        **(
            {
                "mpc_resource_id": "mpc:frame",
                "mpc_display_name": "Frame",
                "mpc_version": "1.2.3",
                "mpc_root": str(root),
                "mpc_design_index": 0,
            }
            | options
        )
    )


@pytest.mark.parametrize(
    ("record", "contract"),
    [
        ({}, LEGACY_SPEC_CONTRACT_VERSION),
        ({"contract_version": "legacy_spec_v0"}, LEGACY_SPEC_CONTRACT_VERSION),
        ({"interface_name": "mpc66-v1"}, MPC66_V1_CONTRACT_VERSION),
        (
            {"interface_name": "mpc66-v1", "spec_path": "/kit/spec/spec.json.in"},
            LEGACY_SPEC_CONTRACT_VERSION,
        ),
        ({"contract_version": "mpc66_v1"}, MPC66_V1_CONTRACT_VERSION),
    ],
)
def test_manifest_registry_resolves_contract(record, contract):
    assert resolve_manifest_mpc_adapter(record).contract_version == contract


def test_registry_rejects_unknown_contracts():
    with pytest.raises(ValueError, match="contract_version is unsupported"):
        resolve_manifest_mpc_adapter({"contract_version": [], "interface_name": "mpc66-v1"})
    with pytest.raises(MpcInitError, match="Unsupported MPC contract version") as error:
        resolve_init_mpc_adapter(_init(mpc_contract_version="v3"))
    assert error.value.code == "mpc_invalid"


def test_init_without_mpc_and_incomplete_legacy_options():
    assert resolve_init_mpc_adapter(_init()) is None
    assert load_init_mpc(_init()) is None
    with pytest.raises(MpcInitError, match="All MPC options must be provided together") as error:
        load_init_mpc(_init(mpc_resource_id="mpc:frame"))
    assert error.value.code == "mpc_options_incomplete"


@pytest.mark.parametrize("version", [None, LEGACY_SPEC_CONTRACT_VERSION])
def test_load_legacy_spec_snapshot(tmp_path, version):
    spec_path = tmp_path / "spec" / "spec.json.in"
    spec_path.parent.mkdir()
    spec_path.write_text(
        json.dumps(
            {
                "resource_id": "mpc:frame",
                "version": "1.2.3",
                "number": 1,
                "designs": [{"directory": "frame", "core_template": {"minimum_area": 100}}],
            }
        )
    )
    record = load_init_mpc(_legacy(tmp_path, mpc_contract_version=version))
    assert record == {
        "contract_version": "legacy_spec_v0",
        "resource_id": "mpc:frame",
        "display_name": "Frame",
        "installed_version": "1.2.3",
        "path": str(tmp_path),
        "spec_path": str(spec_path),
        "design": {"index": 0, "design_name": "Design 1", "directory": "frame"},
        "core_template": {"minimum_area": 100},
    }
    validate_manifest_mpc(record)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("{", "Invalid MPC spec"),
        ("{}", "must contain a designs array"),
        ('{"number": 1, "designs": []}', "design count does not match"),
        ('{"version": "0", "designs": []}', "spec version does not match"),
        ('{"designs": []}', "design index is invalid"),
        ('{"designs": [{}]}', "no core_template object"),
    ],
)
def test_legacy_rejects_invalid_specs(tmp_path, spec, message):
    spec_path = tmp_path / "spec" / "spec.json.in"
    spec_path.parent.mkdir()
    spec_path.write_text(spec)
    with pytest.raises(MpcInitError, match=message) as error:
        load_init_mpc(_legacy(tmp_path))
    assert error.value.code == "mpc_invalid"


def test_legacy_rejects_spec_outside_root(tmp_path):
    kit = tmp_path / "kit"
    (kit / "spec").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (kit / "spec" / "spec.json.in").symlink_to(outside)
    with pytest.raises(MpcInitError, match="spec path escapes its root"):
        load_init_mpc(_legacy(kit))


def test_legacy_rejects_oversized_spec(tmp_path):
    spec_path = tmp_path / "spec" / "spec.json.in"
    spec_path.parent.mkdir()
    with spec_path.open("wb") as handle:
        handle.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(MpcInitError, match="MPC spec is too large"):
        load_init_mpc(_legacy(tmp_path))


@pytest.mark.parametrize(
    "options",
    [
        {"mpc_interface": "mpc66-v1"},
        {"mpc_uid": "user"},
        {"mpc_cell": "top"},
        {"mpc_macro_json": "macro.json"},
        {"mpc_contract_version": "mpc66_v1"},
    ],
)
def test_init_rejects_mixed_contract_options(options):
    with pytest.raises(MpcInitError, match="Cannot mix legacy and MPC66 options") as error:
        resolve_init_mpc_adapter(_init(mpc_design_index=0, **options))
    assert error.value.code == "mpc_invalid"


def test_load_mpc66_without_resource_files():
    record = load_init_mpc(_init(mpc_contract_version="mpc66_v1"))
    assert record == {
        "contract_version": "mpc66_v1",
        "interface_name": "mpc66-v1",
        "resource_id": "mpc:mpc-user-kit",
        "display_name": "MPC66 User Kit",
        "installed_version": "v1",
    }
    validate_manifest_mpc(record)


def test_load_mpc66_trims_init_identity():
    record = load_init_mpc(
        _mpc66(mpc_resource_id=" mpc:frame\t", mpc_display_name=" Frame ", mpc_version=" 1.2.3 ")
    )
    assert record == {
        "contract_version": "mpc66_v1",
        "interface_name": "mpc66-v1",
        "resource_id": "mpc:frame",
        "display_name": "Frame",
        "installed_version": "1.2.3",
    }


@pytest.mark.parametrize(
    ("filename", "explicit"),
    [("macro.json", None), ("macro.json.in", None), ("custom.json", "custom.json")],
)
def test_load_mpc66_macro_metadata(tmp_path, filename, explicit):
    macro = tmp_path / filename
    macro.write_text(json.dumps({"uid": "user", "cell": "top$1", "interface": "mpc66-v1"}))
    record = load_init_mpc(_mpc66(mpc_root=str(tmp_path), mpc_macro_json=explicit, mpc_uid="user"))
    assert record == {
        "contract_version": "mpc66_v1",
        "interface_name": "mpc66-v1",
        "resource_id": "mpc:mpc-user-kit",
        "display_name": "MPC66 User Kit",
        "installed_version": "v1",
        "path": str(tmp_path),
        "macro_path": str(macro),
        "uid": "user",
        "cell_name": "top$1",
    }


@pytest.mark.parametrize("metadata", [{"top": "top$1"}, {"cell": "top$1", "top": "top$1"}])
def test_load_mpc66_macro_top(tmp_path, metadata):
    macro = tmp_path / "macro.json"
    macro.write_text(json.dumps(metadata))
    record = load_init_mpc(_mpc66(mpc_macro_json=str(macro)))
    assert record is not None
    assert record["cell_name"] == "top$1"


@pytest.mark.parametrize(
    ("metadata", "message"),
    [
        ("[]", "must contain an object"),
        ("{", "Expecting property name"),
        ('{"field": NaN}', "Invalid MPC macro JSON constant"),
        ('{"uid": "other"}', "uid does not match"),
        ('{"cell": "other"}', "cell does not match"),
        ('{"top": "other"}', "top does not match"),
        ('{"cell": "top", "top": "other"}', "cell and top must match"),
        ('{"cell": null}', "cell must be a non-empty string"),
        ('{"top": " "}', "top must be a non-empty string"),
        ('{"interface": "other"}', "interface does not match"),
    ],
)
def test_mpc66_rejects_invalid_or_mismatched_metadata(tmp_path, metadata, message):
    macro = tmp_path / "macro.json"
    macro.write_text(metadata)
    with pytest.raises(MpcInitError, match=message) as error:
        load_init_mpc(_mpc66(mpc_macro_json=str(macro), mpc_uid="user", mpc_cell="top"))
    assert error.value.code == "mpc_invalid"


@pytest.mark.parametrize("explicit", [None, "../outside.json", "macro.json"])
def test_mpc66_rejects_macro_path_escape(tmp_path, explicit):
    kit = tmp_path / "kit"
    kit.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (kit / "macro.json").symlink_to(outside)

    with pytest.raises(MpcInitError, match="macro JSON path escapes its root"):
        load_init_mpc(_mpc66(mpc_root=str(kit), mpc_macro_json=explicit))


def test_mpc66_macro_size_limit(tmp_path):
    macro = tmp_path / "macro.json"
    macro.write_bytes(b"{}" + b" " * (1024 * 1024 - 2))
    record = load_init_mpc(_mpc66(mpc_macro_json=str(macro)))
    assert record is not None
    assert record["macro_path"] == str(macro)

    with macro.open("ab") as handle:
        handle.write(b" ")
    with pytest.raises(MpcInitError, match="macro JSON is too large"):
        load_init_mpc(_mpc66(mpc_macro_json=str(macro)))


@pytest.mark.parametrize(
    ("options", "field"),
    [
        ({"mpc_interface": "mpc66_v1"}, "interface_name"),
        ({"mpc_uid": ""}, "uid"),
        ({"mpc_cell": "9top"}, "cell_name"),
        ({"mpc_cell": "foo;bar"}, "cell_name"),
        ({"mpc_resource_id": "invalid"}, "resource_id"),
    ],
)
def test_mpc66_rejects_invalid_init_fields(options, field):
    command = _init(mpc_contract_version="mpc66_v1", **options)
    with pytest.raises(MpcInitError, match=rf"mpc\.{field}") as error:
        load_init_mpc(command)
    assert error.value.code == "mpc_invalid"
