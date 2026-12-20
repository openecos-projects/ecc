"""Export and verify reproducible experiment packages."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from chipcompiler.analysis.diagnostics.evidence import (
    checklist_status,
    flow_status,
    qor_score,
)
from chipcompiler.data.artifacts.identity import design_input_fingerprints, safe_relative
from chipcompiler.project.records.manifest import CONFIG_FILENAME, MANIFEST_FILENAME

SCHEMA_VERSION = 1


_SHA256 = re.compile(r"[0-9a-f]{64}")


def payload_fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def runtime_versions(project: Path) -> dict[str, Any]:
    versions: dict[str, Any] = {}
    command_line = (
        [sys.argv[0], "version", "--json"]
        if getattr(sys, "frozen", False)
        else [sys.executable, "-m", "chipcompiler.cli.main", "version", "--json"]
    )
    try:
        completed = subprocess.run(command_line, capture_output=True, text=True, check=False)
        payload = json.loads(completed.stdout)
        versions["ecc"] = str(payload.get("version", payload.get("ecc", "unknown")))
    except (OSError, json.JSONDecodeError):
        versions["ecc"] = "unknown"
    try:
        from chipcompiler.cli.core.version_info import version_payload
        from chipcompiler.cli.inspection.tool_versions import tool_versions

        versions.update(
            {
                key: str(value)
                for key, value in version_payload().items()
                if key in {"ecc", "dreamplace", "ecc_tools"}
            }
        )
        versions["tools"] = tool_versions()
    except (ImportError, OSError):
        versions["tools"] = {}
    config_path = project / CONFIG_FILENAME
    try:
        config = tomllib.loads(config_path.read_text())
        pdk = config.get("pdk", {})
        versions["pdk"] = {"name": pdk.get("name", "unknown"), "root": pdk.get("root", "unknown")}
        if pdk.get("root"):
            versions["pdk"]["root_exists"] = Path(pdk["root"]).is_dir()
    except (OSError, tomllib.TOMLDecodeError):
        versions["pdk"] = {"name": "unknown", "root": "unknown", "root_exists": False}
    return versions


def dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def export_package(project: Path, workspace: Path, output: Path) -> dict[str, Any]:
    if not workspace.is_dir():
        raise ValueError(f"workspace does not exist: {workspace}")
    if output.is_dir():
        raise ValueError(f"--output must name the package file, not a directory: {output}")
    files: list[Path] = []
    roots = [project / MANIFEST_FILENAME, project / CONFIG_FILENAME]
    for relative in ("home", "config", "reports", "results"):
        candidate = workspace / relative
        if candidate.exists():
            roots.append(candidate)
    roots.extend(workspace.glob("*.json"))
    for root in roots:
        if root.is_file():
            files.append(root)
        elif root.is_dir():
            files.extend(item for item in root.rglob("*") if item.is_file())
    files = sorted(
        path for path in files if not any(part in {".git", "__pycache__"} for part in path.parts)
    )
    staging = output.parent / f".{output.stem}.staging-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    entries = []
    try:
        for source in files:
            relative = safe_relative(project, source)
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            entries.append({"path": relative, "size": target.stat().st_size, "sha256": digest})
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "kind": "ecc-reproducible-export",
            "project": str(project),
            "workspace": str(workspace),
            "created_at": int(time.time()),
            "files": entries,
            "file_fingerprint": payload_fingerprint(entries),
            "runtime": runtime_versions(project),
            "inputs": {
                entry["path"]: entry["sha256"]
                for entry in entries
                if entry["path"] in {"ecc.toml", "project.json"} or "/rtl/" in f"/{entry['path']}"
            },
            "design_inputs": design_input_fingerprints(project, workspace),
        }
        dump_json(staging / "manifest.json", manifest)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(output, "w:gz") as archive:
            archive.add(staging, arcname=".")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"status": "success", "package": str(output), "file_count": len(entries)}


@contextmanager
def read_package(package: Path) -> Iterator[tuple[tarfile.TarFile, dict[str, Any]]]:
    with tarfile.open(package, "r:gz") as archive:
        try:
            member = archive.getmember("./manifest.json")
        except KeyError:
            raise ValueError("package does not contain manifest.json") from None
        stream = archive.extractfile(member)
        if stream is None:
            raise ValueError("package manifest is not a regular file")
        with stream:
            manifest = json.load(stream)
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object")
        yield archive, manifest


def _valid_file_entries(entries: object) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(entries, list):
        return [], ["manifest: files must be a list"]
    valid: list[dict[str, Any]] = []
    errors: list[str] = []
    for entry in entries:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("sha256"), str)
            and isinstance(entry.get("size"), int)
            and not isinstance(entry.get("size"), bool)
        ):
            valid.append(entry)
        else:
            errors.append("manifest: invalid file entry")
    return valid, errors


def verify_package(package: Path) -> dict[str, Any]:
    errors: list[str] = []
    with read_package(package) as (archive, manifest):
        if manifest.get("kind") != "ecc-reproducible-export":
            errors.append("manifest: invalid kind")
        if manifest.get("schema_version") != SCHEMA_VERSION:
            errors.append("manifest: unsupported schema_version")
        raw_entries = manifest.get("files")
        valid_entries, entry_errors = _valid_file_entries(raw_entries)
        errors.extend(entry_errors)
        paths = [entry["path"] for entry in valid_entries]
        if len(paths) != len(set(paths)):
            errors.append("manifest: duplicate file path")
        if manifest.get("file_fingerprint") != payload_fingerprint(
            raw_entries if isinstance(raw_entries, list) else []
        ):
            errors.append("manifest: file_fingerprint mismatch")
        names = {member.name for member in archive.getmembers()}
        for entry in valid_entries:
            name = f"./{entry['path']}"
            if name not in names:
                errors.append(f"missing: {entry['path']}")
                continue
            member = archive.getmember(name)
            stream = archive.extractfile(member)
            if stream is None:
                errors.append(f"unreadable: {entry['path']}")
                continue
            content = stream.read()
            digest = hashlib.sha256(content).hexdigest()
            if len(content) != entry["size"]:
                errors.append(f"size: {entry['path']}")
            if digest != entry["sha256"]:
                errors.append(f"checksum: {entry['path']}")
        expected_inputs = {
            entry["path"]: entry["sha256"]
            for entry in valid_entries
            if entry["path"] in {"ecc.toml", "project.json"} or "/rtl/" in f"/{entry['path']}"
        }
        if manifest.get("inputs") != expected_inputs:
            errors.append("manifest: inputs fingerprint mismatch")
        # Fingerprints of files that are not packed: only their shape can be checked.
        design_inputs = manifest.get("design_inputs", {})
        if not isinstance(design_inputs, dict) or not all(
            isinstance(path, str) and isinstance(digest, str) and _SHA256.fullmatch(digest)
            for path, digest in design_inputs.items()
        ):
            errors.append("manifest: invalid design_inputs")
        for member in archive.getmembers():
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                errors.append(f"unsafe path: {member.name}")
    return {"status": "pass" if not errors else "fail", "package": str(package), "errors": errors}


def package_report(package: Path) -> dict[str, Any]:
    with read_package(package) as (archive, manifest):
        files = manifest.get("files", [])
        if not isinstance(files, list):
            raise ValueError("manifest: files must be a list")
        payloads: dict[str, Any] = {}
        invalid_json: list[str] = []
        for member in archive.getmembers():
            if member.isfile() and member.name.endswith(".json"):
                stream = archive.extractfile(member)
                if stream is None:
                    invalid_json.append(member.name)
                    continue
                try:
                    payloads[member.name] = json.load(stream)
                except (json.JSONDecodeError, OSError):
                    invalid_json.append(member.name)
                    continue
        flow_name, flow = next(
            (
                (name, value)
                for name, value in payloads.items()
                if name.endswith("flow.json") and isinstance(value, dict)
            ),
            (None, {}),
        )
        checklist_name, checklist = next(
            (
                (name, value)
                for name, value in payloads.items()
                if "checklist" in name and isinstance(value, dict)
            ),
            (None, {}),
        )
        qor_name, qor = next(
            (
                (name, value)
                for name, value in payloads.items()
                if "qor" in name and isinstance(value, dict)
            ),
            (None, {}),
        )
        summary = summarize_evidence(flow, checklist, qor, payloads)
        return {
            "kind": manifest.get("kind"),
            "schema_version": manifest.get("schema_version"),
            "workspace": manifest.get("workspace"),
            "created_at": manifest.get("created_at"),
            "file_count": len(files),
            "total_bytes": sum(
                entry["size"]
                for entry in files
                if isinstance(entry, dict)
                and isinstance(entry.get("size"), int)
                and not isinstance(entry.get("size"), bool)
            ),
            "file_fingerprint": manifest.get("file_fingerprint"),
            "runtime": manifest.get("runtime", {}),
            "inputs": manifest.get("inputs", {}),
            "design_inputs": manifest.get("design_inputs", {}),
            "summary": {
                **summary,
                "sources": {
                    "flow": flow_name,
                    "checklist": checklist_name,
                    "qor": qor_name,
                    "violations": "embedded-json"
                    if summary["violation_count"] != "unknown"
                    else None,
                },
                "reasons": {
                    "flow": "ok" if flow_name else "missing",
                    "checklist": "invalid"
                    if any("checklist" in name for name in invalid_json)
                    else "ok"
                    if checklist_name
                    else "missing",
                    "qor": "ok" if qor_name else "missing",
                    "violations": "ok" if summary["violation_count"] != "unknown" else "missing",
                },
            },
            "verification": verify_package(package),
        }


def package_file_matches(path: str, kind: str) -> bool:
    if kind == "all":
        return True
    if kind == "rtl":
        return path.endswith((".v", ".sv", ".vh", ".svh")) or "/rtl/" in f"/{path}"
    if kind == "config":
        return path.endswith((".toml", ".tcl", ".yaml", ".yml")) or "/config/" in f"/{path}"
    if kind == "flow":
        return path.endswith("flow.json") or "/flow" in path
    if kind == "checklist":
        return "checklist" in path
    if kind == "signoff":
        return "signoff" in path or "/reports/" in path
    raise ValueError(f"unknown package file type: {kind}")


def _first_number(value: Any, keys: set[str]) -> float | None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in keys and isinstance(child, (int, float)):
                return float(child)
            result = _first_number(child, keys)
            if result is not None:
                return result
    elif isinstance(value, list):
        for child in value:
            result = _first_number(child, keys)
            if result is not None:
                return result
    return None


def summarize_evidence(
    flow: dict[str, Any], checklist: dict[str, Any], qor: dict[str, Any], payloads: Any
) -> dict[str, Any]:
    # The readers `ecc diagnose run` uses, so a package is rated like its workspace.
    violation_count = _first_number(payloads, {"violation_count", "violations", "error_count"})
    score = qor_score(qor)
    return {
        "flow_status": flow_status(flow),
        "checklist_status": checklist_status(checklist),
        "qor": score if score is not None else "unknown",
        "violation_count": int(violation_count) if violation_count is not None else "unknown",
    }
