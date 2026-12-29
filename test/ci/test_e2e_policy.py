"""Tests for .github/e2e.toml policy and tiered E2E design selection."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "select-e2e-designs.py"
POLICY_PATH = REPO_ROOT / ".github" / "e2e.toml"

PINNED_DESIGNS = [
    "APU",
    "BM64",
    "Bstage-rv32e-64B-icache",
    "Cstage-rv32e-axi",
    "Dstage-rv32e",
    "Estage-minirv",
    "Fstage-scpu",
    "aes",
    "gcd_icg",
    "mpc",
    "mpw",
    "picorv32a",
    "usb",
    "xtea",
    "y_huff",
    "zipdiv",
]


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("select_e2e_designs_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SELECT_E2E = _load_module()


def _make_designs_dir(tmp_path: Path, names: list[str]) -> Path:
    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    for name in names:
        design_dir = designs_dir / name
        design_dir.mkdir()
        (design_dir / "ecc.toml").write_text(f'[design]\nname = "{name}"\n', encoding="utf-8")
    return designs_dir


def test_repo_e2e_toml_is_valid_and_covers_expected_canaries() -> None:
    policy = SELECT_E2E.load_policy(POLICY_PATH)
    assert policy == SELECT_E2E.E2EPolicy(
        excluded=("xtea",),
        pr_canary=("gcd_icg", "usb", "Dstage-rv32e", "picorv32a", "mpw"),
    )


def test_normal_pull_request_selects_canary_designs(tmp_path: Path) -> None:
    designs_dir = _make_designs_dir(tmp_path, PINNED_DESIGNS)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--policy",
            str(POLICY_PATH),
            "--designs-dir",
            str(designs_dir),
            "--event",
            "pull_request",
            "--base-ref",
            "main",
            "--labels-json",
            '["enhancement"]',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    outputs = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    assert outputs["mode"] == "canary"
    assert json.loads(outputs["designs"]) == sorted(
        ["gcd_icg", "usb", "Dstage-rv32e", "picorv32a", "mpw"]
    )


@pytest.mark.parametrize(
    ("event_name", "base_ref", "labels_json", "extra_args"),
    [
        ("pull_request", "main", '["ci:full-e2e"]', ()),
        ("pull_request", "main", "[]", ("--force-full",)),
        ("pull_request", "release/v0.2.0-alpha.1", "[]", ()),
        ("merge_group", "", "[]", ()),
        ("schedule", "", "[]", ()),
        ("workflow_dispatch", "", "[]", ()),
    ],
)
def test_full_e2e_triggers_select_all_non_excluded_designs(
    tmp_path: Path,
    event_name: str,
    base_ref: str,
    labels_json: str,
    extra_args: tuple[str, ...],
) -> None:
    designs_dir = _make_designs_dir(tmp_path, PINNED_DESIGNS)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--policy",
            str(POLICY_PATH),
            "--designs-dir",
            str(designs_dir),
            "--event",
            event_name,
            "--base-ref",
            base_ref,
            "--labels-json",
            labels_json,
            *extra_args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    outputs = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    assert outputs["mode"] == "full"
    expected_full = sorted(name for name in PINNED_DESIGNS if name != "xtea")
    assert json.loads(outputs["designs"]) == expected_full
    assert len(expected_full) == 15


def test_rejects_overlap_between_excluded_and_pr_canary(tmp_path: Path) -> None:
    policy_file = tmp_path / "e2e.toml"
    policy_file.write_text('excluded = ["usb"]\npr_canary = ["usb", "mpw"]\n', encoding="utf-8")
    with pytest.raises(SELECT_E2E.E2EPolicyError, match="must not be excluded: usb"):
        SELECT_E2E.load_policy(policy_file)


def test_rejects_missing_canary_design_even_on_full_event(tmp_path: Path) -> None:
    designs_dir = _make_designs_dir(tmp_path, ["gcd_icg", "usb", "mpw"])
    policy = SELECT_E2E.load_policy(POLICY_PATH)
    with pytest.raises(
        SELECT_E2E.E2EPolicyError, match="missing/excluded designs: Dstage-rv32e, picorv32a"
    ):
        SELECT_E2E.select_designs(
            policy=policy,
            discovered=SELECT_E2E.discover_designs(designs_dir),
            event_name="merge_group",
        )


def test_discover_rejects_unsafe_names_and_ignores_symlinks(tmp_path: Path) -> None:
    designs_dir = _make_designs_dir(tmp_path, ["gcd_icg"])
    external = tmp_path / "external"
    external.mkdir()
    (external / "ecc.toml").write_text('[design]\nname = "ext"\n', encoding="utf-8")
    (designs_dir / "linked_design").symlink_to(external)
    assert SELECT_E2E.discover_designs(designs_dir) == ["gcd_icg"]

    bad_dir = designs_dir / "bad;name"
    bad_dir.mkdir()
    (bad_dir / "ecc.toml").write_text('[design]\nname = "bad"\n', encoding="utf-8")
    with pytest.raises(SELECT_E2E.E2EPolicyError, match="invalid design name"):
        SELECT_E2E.discover_designs(designs_dir)


def test_ci_pytest_shards_partition_all_test_files() -> None:
    script = REPO_ROOT / ".github" / "scripts" / "run-ci-pytest.sh"
    unit1 = subprocess.run(
        ["bash", str(script), "list-shard", "unit-1"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    unit2 = subprocess.run(
        ["bash", str(script), "list-shard", "unit-2"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert unit1 and unit2
    assert set(unit1).isdisjoint(unit2)
    expected = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "test").rglob("*.py")
        if ".venv" not in path.parts
        and (path.name.startswith("test_") or path.name.endswith("_test.py"))
    }
    dedicated = {
        "test/formal/test_architecture_guard.py",
        "test/integration/test_rtl2gds_flow.py",
    }
    assert set(unit1) | set(unit2) | dedicated == expected
