#!/usr/bin/env python3
"""Validate .github/revision.toml and emit versions in json, github, or env format.

Mirrors the schema and output contract of nix/revisions.nix using only Python 3.11+
stdlib (tomllib) so CI jobs do not need to install Nix just to read revision.toml.
Also rejects empty or multiline metadata strings to keep GITHUB_OUTPUT emission safe.
"""

import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_REVISION_FILE = Path(__file__).resolve().parents[2] / ".github" / "revision.toml"

REQUIRED: dict[str, tuple[str, ...]] = {
    "oss_cad_suite": (
        "version",
        "sha256",
    ),
    "placeopt": (
        "repo",
        "workflow",
        "run_id",
        "git_commit",
        "ecc_tools_commit",
        "profile",
        "artifact",
        "archive",
        "root_marker",
        "sha256",
    ),
    "kepler-formal": (
        "repo",
        "release",
        "version",
        "git_commit",
        "archive",
        "sha256",
    ),
    "pdk": (
        "repo",
        "release",
        "git_commit",
    ),
    "e2e-designs": (
        "repo",
        "git_commit",
        "sha256",
    ),
}

SHA_SECTIONS: tuple[str, ...] = (
    "oss_cad_suite",
    "placeopt",
    "kepler-formal",
    "e2e-designs",
)

COMMIT_SECTIONS: tuple[str, ...] = (
    "placeopt",
    "kepler-formal",
    "pdk",
    "e2e-designs",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


class RevisionError(ValueError):
    """Raised when revision.toml fails schema or value validation."""


def validate_manifest(manifest: Any) -> dict[str, dict[str, Any]]:
    """Validate parsed TOML manifest with the same strict rules as nix/revisions.nix."""
    if not isinstance(manifest, dict):
        raise RevisionError("revision.toml root must be a table")

    missing: list[str] = []
    non_table_sections: list[str] = []
    for section in sorted(REQUIRED):
        if section not in manifest:
            missing.append(section)
        elif not isinstance(manifest[section], dict):
            non_table_sections.append(section)
        else:
            table = manifest[section]
            for field in REQUIRED[section]:
                if field not in table:
                    missing.append(f"{section}.{field}")

    if non_table_sections:
        raise RevisionError(
            f"revision.toml sections must be tables: {', '.join(non_table_sections)}"
        )

    if missing:
        raise RevisionError(f"revision.toml missing required fields: {', '.join(missing)}")

    unexpected: list[str] = []
    for section in sorted(REQUIRED):
        allowed = set(REQUIRED[section])
        for field in sorted(manifest[section]):
            if field not in allowed:
                unexpected.append(f"{section}.{field}")

    if unexpected:
        raise RevisionError(f"revision.toml contains unsupported fields: {', '.join(unexpected)}")

    unknown_sections = sorted(section for section in manifest if section not in REQUIRED)
    if unknown_sections:
        raise RevisionError(
            f"revision.toml contains unknown sections: {', '.join(unknown_sections)}"
        )

    bad_sha = [
        section
        for section in SHA_SECTIONS
        if not isinstance(manifest[section]["sha256"], str)
        or _SHA256_RE.fullmatch(manifest[section]["sha256"]) is None
    ]
    if bad_sha:
        raise RevisionError(f"revision.toml has invalid SHA-256 values in: {', '.join(bad_sha)}")

    bad_commits = [
        section
        for section in COMMIT_SECTIONS
        if not isinstance(manifest[section]["git_commit"], str)
        or _COMMIT_RE.fullmatch(manifest[section]["git_commit"]) is None
    ]
    if bad_commits:
        raise RevisionError(f"revision.toml has invalid Git commits in: {', '.join(bad_commits)}")

    ecc_tools_commit = manifest["placeopt"]["ecc_tools_commit"]
    if not isinstance(ecc_tools_commit, str) or _COMMIT_RE.fullmatch(ecc_tools_commit) is None:
        raise RevisionError("revision.toml has invalid placeopt.ecc_tools_commit")

    run_id = manifest["placeopt"]["run_id"]
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise RevisionError("revision.toml has invalid run ID for placeopt")

    bad_values: list[str] = []
    for section in sorted(REQUIRED):
        for field in REQUIRED[section]:
            if section == "placeopt" and field == "run_id":
                continue
            value = manifest[section][field]
            if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
                bad_values.append(f"{section}.{field}")
    if bad_values:
        raise RevisionError(f"revision.toml has invalid string values in: {', '.join(bad_values)}")

    return manifest


def load_manifest(path: Path = DEFAULT_REVISION_FILE) -> dict[str, dict[str, Any]]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RevisionError(f"cannot read revision file {path}: {exc}") from exc
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RevisionError(f"invalid TOML in {path}: {exc}") from exc
    return validate_manifest(parsed)


def flatten_manifest(manifest: dict[str, dict[str, Any]]) -> dict[str, str]:
    flat: dict[str, str] = {}
    for section, values in manifest.items():
        prefix = section.replace("-", "_")
        for name, value in values.items():
            flat[f"{prefix}_{name}"] = str(value)
    return dict(sorted(flat.items()))


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def format_output(manifest: dict[str, dict[str, Any]], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    flat = flatten_manifest(manifest)
    if fmt == "github":
        return "".join(f"{key}={value}\n" for key, value in flat.items())
    if fmt == "env":
        return "".join(
            f"export REVISIONS_{key.upper()}={_shell_quote(value)}\n" for key, value in flat.items()
        )
    raise ValueError(f"unsupported format: {fmt}")


def _usage() -> str:
    return "usage: list-versions.py [--format json|github|env] [--file PATH]"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    fmt = "json"
    revision_file = DEFAULT_REVISION_FILE

    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--format":
            if index + 1 >= len(args):
                print("missing value for --format", file=sys.stderr)
                return 2
            fmt = args[index + 1]
            index += 2
        elif arg == "--file":
            if index + 1 >= len(args):
                print("missing value for --file", file=sys.stderr)
                return 2
            revision_file = Path(args[index + 1])
            index += 2
        elif arg in ("-h", "--help"):
            print(_usage())
            return 0
        else:
            print(f"unknown argument: {arg}", file=sys.stderr)
            return 2

    if fmt not in ("json", "github", "env"):
        print(f"unsupported format: {fmt}", file=sys.stderr)
        return 2

    try:
        manifest = load_manifest(revision_file)
    except RevisionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    sys.stdout.write(format_output(manifest, fmt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
