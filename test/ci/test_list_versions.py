"""Tests for .github/scripts/list-versions.py validation and output parity."""

import copy
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomli_w

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "list-versions.py"
REVISION_TOML = REPO_ROOT / ".github" / "revision.toml"
REVISIONS_NIX = REPO_ROOT / "nix" / "revisions.nix"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("list_versions_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


LIST_VERSIONS = _load_module()


def _valid_manifest() -> dict[str, dict[str, Any]]:
    return copy.deepcopy(tomllib.loads(REVISION_TOML.read_text(encoding="utf-8")))


def _write_toml(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "revision.toml"
    path.write_text(tomli_w.dumps(payload), encoding="utf-8")
    return path


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _extract_nix_list(source: str, binding: str) -> tuple[str, ...]:
    match = re.search(rf"{re.escape(binding)}\s*=\s*\[(.*?)\];", source, re.DOTALL)
    assert match is not None, f"missing {binding} in nix/revisions.nix"
    return tuple(re.findall(r'"([^"]+)"', match.group(1)))


def test_schema_matches_nix_revisions() -> None:
    nix_text = REVISIONS_NIX.read_text(encoding="utf-8")
    required_block = re.search(r"required\s*=\s*\{(.*?)\n\s*\};", nix_text, re.DOTALL)
    assert required_block is not None
    nix_required = {
        section: tuple(re.findall(r'"([^"]+)"', body))
        for section, body in re.findall(
            r"([A-Za-z0-9_-]+)\s*=\s*\[(.*?)\];", required_block.group(1), re.DOTALL
        )
    }
    assert nix_required == LIST_VERSIONS.REQUIRED
    assert _extract_nix_list(nix_text, "shaSections") == LIST_VERSIONS.SHA_SECTIONS
    assert _extract_nix_list(nix_text, "commitSections") == LIST_VERSIONS.COMMIT_SECTIONS


def test_repo_revision_toml_passes_and_emits_all_formats() -> None:
    expected = _valid_manifest()

    json_proc = _run_cli("--format", "json")
    assert json_proc.returncode == 0, json_proc.stderr
    assert json.loads(json_proc.stdout) == expected

    github_proc = _run_cli("--format", "github")
    assert github_proc.returncode == 0, github_proc.stderr
    github_kv = dict(line.split("=", 1) for line in github_proc.stdout.splitlines())
    expected_flat = {
        f"{section.replace('-', '_')}_{field}": str(value)
        for section, values in expected.items()
        for field, value in values.items()
    }
    assert github_kv == expected_flat

    env_proc = _run_cli("--format", "env")
    assert env_proc.returncode == 0, env_proc.stderr
    expected_env = [
        f"export REVISIONS_{key.upper()}='{value}'" for key, value in sorted(expected_flat.items())
    ]
    assert env_proc.stdout.splitlines() == expected_env


def test_default_format_is_json_and_help_exits_zero() -> None:
    default_proc = _run_cli()
    assert default_proc.returncode == 0, default_proc.stderr
    assert json.loads(default_proc.stdout) == _valid_manifest()

    help_proc = _run_cli("--help")
    assert help_proc.returncode == 0
    assert "usage:" in help_proc.stdout


@pytest.mark.parametrize(
    "cli_args",
    [
        ("--format",),
        ("--format", "yaml"),
        ("--file",),
        ("--unknown",),
    ],
)
def test_invalid_cli_arguments_return_exit_2(cli_args: tuple[str, ...]) -> None:
    proc = _run_cli(*cli_args)
    assert proc.returncode == 2


def test_missing_section_is_rejected(tmp_path: Path) -> None:
    data = _valid_manifest()
    del data["pdk"]
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="missing required fields: pdk"):
        LIST_VERSIONS.load_manifest(path)


def test_missing_field_is_rejected(tmp_path: Path) -> None:
    data = _valid_manifest()
    del data["placeopt"]["root_marker"]
    path = _write_toml(tmp_path, data)
    with pytest.raises(
        LIST_VERSIONS.RevisionError, match="missing required fields: placeopt.root_marker"
    ):
        LIST_VERSIONS.load_manifest(path)


def test_unexpected_field_is_rejected(tmp_path: Path) -> None:
    data = _valid_manifest()
    data["pdk"]["extra"] = "nope"
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="contains unsupported fields: pdk.extra"):
        LIST_VERSIONS.load_manifest(path)


def test_unknown_section_is_rejected(tmp_path: Path) -> None:
    data = _valid_manifest()
    data["mystery"] = {"version": "1"}
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="contains unknown sections: mystery"):
        LIST_VERSIONS.load_manifest(path)


@pytest.mark.parametrize("section", ["oss_cad_suite", "placeopt", "kepler-formal", "e2e-designs"])
@pytest.mark.parametrize("bad_sha", ["abc123", "A" * 64, "g" * 64, "0" * 63, "0" * 65])
def test_invalid_sha256_is_rejected(tmp_path: Path, section: str, bad_sha: str) -> None:
    data = _valid_manifest()
    data[section]["sha256"] = bad_sha
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match=f"invalid SHA-256 values in: {section}"):
        LIST_VERSIONS.load_manifest(path)


@pytest.mark.parametrize("section", ["placeopt", "kepler-formal", "pdk", "e2e-designs"])
@pytest.mark.parametrize("bad_commit", ["abc123", "F" * 40, "z" * 40, "0" * 39, "0" * 41])
def test_invalid_git_commit_is_rejected(tmp_path: Path, section: str, bad_commit: str) -> None:
    data = _valid_manifest()
    data[section]["git_commit"] = bad_commit
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match=f"invalid Git commits in: {section}"):
        LIST_VERSIONS.load_manifest(path)


@pytest.mark.parametrize("bad_commit", ["abc123", "F" * 40, "z" * 40, "0" * 39, "0" * 41])
def test_invalid_placeopt_ecc_tools_commit_is_rejected(tmp_path: Path, bad_commit: str) -> None:
    data = _valid_manifest()
    data["placeopt"]["ecc_tools_commit"] = bad_commit
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="invalid placeopt.ecc_tools_commit"):
        LIST_VERSIONS.load_manifest(path)


@pytest.mark.parametrize("bad_run_id", [0, -5, True, False, "12345"])
def test_invalid_placeopt_run_id_is_rejected(tmp_path: Path, bad_run_id: Any) -> None:
    data = _valid_manifest()
    data["placeopt"]["run_id"] = bad_run_id
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="invalid run ID for placeopt"):
        LIST_VERSIONS.load_manifest(path)


def test_multiline_or_empty_string_is_rejected(tmp_path: Path) -> None:
    data = _valid_manifest()
    data["pdk"]["release"] = "v2\ninjected=1"
    path = _write_toml(tmp_path, data)
    with pytest.raises(LIST_VERSIONS.RevisionError, match="invalid string values in: pdk.release"):
        LIST_VERSIONS.load_manifest(path)

    proc = _run_cli("--format", "github", "--file", str(path))
    assert proc.returncode == 1
    assert "error:" in proc.stderr


def test_shell_quoting_handles_single_quotes() -> None:
    data = _valid_manifest()
    data["pdk"]["release"] = "v2'beta"
    rendered = LIST_VERSIONS.format_output(data, "env")
    assert "export REVISIONS_PDK_RELEASE='v2'\\''beta'\n" in rendered
