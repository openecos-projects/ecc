"""Check supervisor schema lookup against the contracts used by the installer."""

from pathlib import Path

from chipcompiler.runtime.supervisor import repro, validation


def test_supervisor_resolves_repository_contracts():
    contracts = Path(__file__).resolve().parents[2] / "contracts"
    assert validation._TOOL_RESULT_SCHEMA_PATH.samefile(contracts / "tool-result.v1.schema.json")
    assert repro._REPRO_SCHEMA_PATH.samefile(contracts / "repro-manifest.v1.schema.json")
