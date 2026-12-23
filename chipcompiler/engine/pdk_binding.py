import hashlib
import json
from pathlib import Path
from typing import Any


def pdk_binding_content_hash(
    spec: dict[str, Any],
    bindings: dict[str, Any],
) -> str:
    digest = hashlib.sha256()
    digest.update(str(spec.get("familyId", "")).encode())
    digest.update(str(spec.get("version") or bindings.get("version") or "").encode())
    digest.update(json.dumps(spec.get("overrides", {}), sort_keys=True).encode())
    for path in _selected_paths(spec, bindings):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _selected_paths(spec: dict[str, Any], bindings: dict[str, Any]) -> list[Path]:
    from chipcompiler.data.pdk import get_pdk

    family = spec["familyId"].strip().lower()
    manual = spec["mode"] == "manual"
    if not manual or family == "ics55":
        try:
            pdk = get_pdk(
                family,
                pdk_root=bindings["root"],
                overrides=pdk_overrides_from_binding(spec, bindings),
            )
        except (OSError, ValueError):
            if family == "ics55":
                # Never report a resolved binding with a hash of just the metadata.
                raise
            return []
        if not manual:
            views = [pdk.tech, *pdk.lefs, *pdk.libs, pdk.mapping_file]
            return [path for path in views if path is not None and path.is_file()]

    # The spec validator has already checked the complete manual file binding.
    return [Path(bindings["files"][ref["fileId"]]) for ref in spec["files"]]


def pdk_overrides_from_binding(spec: dict[str, Any], bindings: dict[str, Any]) -> dict[str, Any]:
    overrides = dict(spec.get("overrides", {}))
    files = bindings.get("files", {})
    by_role: dict[str, list[str]] = {}
    for ref in spec.get("files", []):
        path = files.get(ref.get("fileId")) if isinstance(files, dict) else None
        if isinstance(path, str):
            by_role.setdefault(ref["role"], []).append(path)
    if by_role.get("tech"):
        overrides["tech"] = by_role["tech"][0]
    if by_role.get("lef"):
        overrides["lefs"] = by_role["lef"]
    if by_role.get("liberty"):
        overrides["libs"] = by_role["liberty"]
    if by_role.get("mapping"):
        overrides["mapping_file"] = by_role["mapping"][0]
    return overrides
