#!/usr/bin/env python3
"""Read .github/e2e.toml and select E2E designs for CI runs."""

import argparse
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_POLICY_FILE = Path(__file__).resolve().parents[2] / ".github" / "e2e.toml"
FULL_E2E_LABEL = "ci:full-e2e"
_DESIGN_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class E2EPolicyError(ValueError):
    """Raised when .github/e2e.toml or design selection inputs are invalid."""


@dataclass(frozen=True)
class E2EPolicy:
    excluded: tuple[str, ...]
    pr_canary: tuple[str, ...]


def _validate_design_name(name: str, source: str) -> str:
    if name in (".", "..") or _DESIGN_NAME_RE.fullmatch(name) is None:
        raise E2EPolicyError(f"{source} contains invalid design name: {name!r}")
    return name


def _parse_design_list(raw: Any, field: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise E2EPolicyError(f"e2e.toml '{field}' must be a list of design names")
    if not allow_empty and not raw:
        raise E2EPolicyError(f"e2e.toml '{field}' must not be empty")
    seen: set[str] = set()
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise E2EPolicyError(f"e2e.toml '{field}' entries must be strings")
        _validate_design_name(entry, f"e2e.toml '{field}'")
        if entry in seen:
            raise E2EPolicyError(f"e2e.toml '{field}' contains duplicate design: {entry}")
        seen.add(entry)
        items.append(entry)
    return tuple(items)


def load_policy(path: Path = DEFAULT_POLICY_FILE) -> E2EPolicy:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise E2EPolicyError(f"cannot read e2e policy {path}: {exc}") from exc
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise E2EPolicyError(f"invalid TOML in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise E2EPolicyError("e2e.toml root must be a table")

    unknown = sorted(set(parsed) - {"excluded", "pr_canary"})
    if unknown:
        raise E2EPolicyError(f"e2e.toml contains unknown keys: {', '.join(unknown)}")
    if "excluded" not in parsed:
        raise E2EPolicyError("e2e.toml missing required key: excluded")
    if "pr_canary" not in parsed:
        raise E2EPolicyError("e2e.toml missing required key: pr_canary")

    excluded = _parse_design_list(parsed["excluded"], "excluded", allow_empty=True)
    pr_canary = _parse_design_list(parsed["pr_canary"], "pr_canary", allow_empty=False)

    overlap = sorted(set(excluded) & set(pr_canary))
    if overlap:
        raise E2EPolicyError(
            f"e2e.toml pr_canary designs must not be excluded: {', '.join(overlap)}"
        )
    return E2EPolicy(excluded=excluded, pr_canary=pr_canary)


def discover_designs(designs_dir: Path) -> list[str]:
    if not designs_dir.is_dir():
        raise E2EPolicyError(f"designs directory not found: {designs_dir}")
    discovered: list[str] = []
    for entry in sorted(designs_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        manifest = entry / "ecc.toml"
        if manifest.is_symlink() or not manifest.is_file():
            continue
        discovered.append(_validate_design_name(entry.name, f"designs directory {designs_dir}"))
    if not discovered:
        raise E2EPolicyError(f"no designs (*/ecc.toml) found under {designs_dir}")
    return discovered


def resolve_mode(
    *, event_name: str, base_ref: str, labels: set[str], force_full: bool = False
) -> str:
    """Return 'canary' for normal PRs, or 'full' for full-matrix triggers."""
    if force_full or event_name != "pull_request":
        return "full"
    if base_ref.startswith("release/v"):
        return "full"
    if FULL_E2E_LABEL in labels:
        return "full"
    return "canary"


def select_designs(
    *,
    policy: E2EPolicy,
    discovered: list[str],
    event_name: str,
    base_ref: str = "",
    labels: set[str] | None = None,
    force_full: bool = False,
) -> tuple[str, list[str]]:
    excluded = set(policy.excluded)
    available = sorted(name for name in discovered if name not in excluded)
    if not available:
        raise E2EPolicyError("no non-excluded designs available")

    available_set = set(available)
    missing_canary = sorted(name for name in policy.pr_canary if name not in available_set)
    if missing_canary:
        raise E2EPolicyError(
            f"e2e.toml pr_canary references missing/excluded designs: {', '.join(missing_canary)}"
        )

    mode = resolve_mode(
        event_name=event_name,
        base_ref=base_ref,
        labels=labels or set(),
        force_full=force_full,
    )
    selected = sorted(policy.pr_canary) if mode == "canary" else available
    return mode, selected


def _parse_labels_json(raw: str) -> set[str]:
    if not raw.strip():
        return set()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise E2EPolicyError(f"invalid labels JSON: {exc}") from exc
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise E2EPolicyError("labels JSON must be an array of strings")
    return set(parsed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY_FILE)
    parser.add_argument("--designs-dir", type=Path, required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--base-ref", default="")
    parser.add_argument("--labels-json", default="[]")
    parser.add_argument("--force-full", action="store_true")

    args = parser.parse_args(argv)
    try:
        policy = load_policy(args.policy)
        discovered = discover_designs(args.designs_dir)
        labels = _parse_labels_json(args.labels_json)
        mode, selected = select_designs(
            policy=policy,
            discovered=discovered,
            event_name=args.event,
            base_ref=args.base_ref,
            labels=labels,
            force_full=args.force_full,
        )
        print(f"mode={mode}")
        print("designs=" + json.dumps(selected))
        return 0
    except E2EPolicyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
