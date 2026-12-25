"""ICS55 v2 installation requirements, separate from the libraries fed to synthesis."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .model import PDK
from .profile_catalog import (
    _TIERS,
    CCS,
    CORE,
    CORNERS,
    EXTRA,
    NLDM,
    PROFILES,
    SCHEMA,
    STA,
    VARIANTS,
    MissingTier,
    liberty_path,
    missing_tier,
    require_installed_liberty,
    validate_ics55_cell_paths,
)

__all__ = [
    "CCS",
    "CORE",
    "CORNERS",
    "EXTRA",
    "NLDM",
    "PROFILES",
    "SCHEMA",
    "STA",
    "VARIANTS",
    "MissingTier",
    "ProfileReport",
    "inspect_profile",
    "liberty_path",
    "missing_signoff",
    "missing_tier",
    "project_sta",
    "rcx_paths",
    "require_installed_liberty",
]

_CONFIGS = Path(__file__).resolve().parents[2] / "tools/ecc/configs"


def rcx_paths(pdk: PDK) -> list[Path]:
    from chipcompiler.data.workspace.tool_configs import tool_config

    rcx = tool_config(_CONFIGS, "rcx_ecc.json", pdk)
    paths = [Path(rcx["mapping_file"])]
    paths.extend(
        Path(corner[key])
        for corner in rcx["corners"]
        for key in ("process_file", "itf_file", "captab_file")
        if corner.get(key)
    )
    return paths


def _load_release_hashes(root: Path) -> dict[Path, str] | None:
    """Load one release layout, with all paths relative to the PDK root."""
    legacy = root / "release-files.sha256"
    base = root / "sha256/release-files.sha256"
    ccs = root / "sha256/release-ccs-lib-files.sha256"
    manifests = [path for path in (base, ccs, legacy) if path.exists()]
    if not manifests:
        return None
    if legacy in manifests and len(manifests) > 1:
        raise ValueError("Ambiguous PDK manifests: found checksums in both the root and sha256/")
    if ccs in manifests and base not in manifests:
        raise ValueError(f"{ccs} requires {base}")

    hashes = {}
    for manifest in manifests:
        for number, line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
            match = re.fullmatch(r"([0-9a-f]{64}) [ *](\S.*)", line)
            if not match:
                raise ValueError(f"{manifest}:{number}: invalid SHA-256 entry")
            digest, name = match.groups()
            path = Path(name)
            if path in hashes:
                raise ValueError(f"{manifest}:{number}: duplicate path {path}")
            hashes[path] = digest
    return hashes


def _invalid_files(root: Path, paths: set[Path]) -> set[Path]:
    """Check extracted release files against the upstream manifests when supplied."""
    hashes = _load_release_hashes(root)
    if hashes is None:
        return set()
    invalid = set()
    for path in paths:
        with (root / path).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != hashes.get(path):
                invalid.add(path)
    return invalid


@dataclass(frozen=True)
class ProfileReport:
    detected_pdk_profile: str | None
    available_corners: list[str]
    detected_pdk_extensions: list[str]
    available_ccs_packages: list[str]
    missing_files: list[str]
    invalid_files: list[str]
    missing_pdk_tier: str | None
    install_hint: str | None

    @property
    def problem(self) -> str | None:
        if self.invalid_files:
            return f"PDK SHA-256 mismatch: {', '.join(self.invalid_files)}"
        if self.missing_files:
            message = f"Missing PDK files: {', '.join(self.missing_files)}"
            if self.install_hint:
                message += f" ({self.missing_pdk_tier}). Run `{self.install_hint}`."
            return message
        return None


def project_sta(pdk: PDK, params: dict) -> dict:
    from chipcompiler.data.workspace.tool_configs import tool_config

    sta = tool_config(_CONFIGS, "sta_ecc.json", pdk)
    return {key: params.get(f"sta.{key}", sta[key]) for key in ("liberty", "signoff")}


def missing_signoff(pdk: PDK, sta: dict) -> list[Path]:
    """Resolve the same PVT/RC choices as STA, including early models."""
    from chipcompiler.data.workspace.sta_liberty import select_liberty_group

    assert pdk.root is not None
    paths = list(pdk.libs)
    try:
        for scenario in sta.get("signoff", []):
            for corner, rcs in scenario.items():
                for rc in rcs:
                    group = select_liberty_group(sta.get("liberty", []), corner, rc)
                    if group:
                        paths.extend(
                            Path(path.lstrip("/") if path.startswith("/IP/") else path)
                            for key in ("path", "min_path")
                            for path in group.get(key, [])
                        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f"Invalid STA Liberty or signoff configuration: {exc}") from exc
    validate_ics55_cell_paths(paths)
    return [
        path.relative_to(pdk.root) if path.is_relative_to(pdk.root) else path
        for path in dict.fromkeys(paths)
        if path.name in _TIERS and not (pdk.root / path).is_file()
    ]


def inspect_profile(
    pdk: PDK, profile: str, *, params: dict, check_hashes: bool = False, require_rcx: bool = True
) -> ProfileReport:
    """Detect cumulative NLDM coverage and independently installed CCS packages."""
    root = pdk.root
    assert root is not None
    # A project checks its effective RCX inputs through selected-step readiness.
    base = [*pdk.lefs, *pdk.gds]
    if require_rcx:
        base.extend(rcx_paths(pdk))
    if pdk.tech:
        base.append(pdk.tech)
    base = [path.relative_to(root) if path.is_relative_to(root) else path for path in base]
    models = {path for group in (*NLDM.values(), *CCS.values()) for path in group}
    present = {path for path in models.union(base) if (root / path).is_file()}
    release_files = models.union(
        path for path in base if path.suffix == ".gds" and not path.is_absolute()
    )
    invalid = _invalid_files(root, present & release_files) if check_hashes else set()
    valid = present - invalid
    available = [corner for corner, files in NLDM.items() if valid.issuperset(files)]
    detected = None
    if valid.issuperset(base):
        for name, corners in CORNERS.items():
            if set(corners).issubset(available):
                detected = f"ics55-9t-{name}"

    required = CORNERS["lite" if profile == "auto" else profile]
    missing = [path for path in base if path not in present]
    missing.extend(path for corner in required for path in NLDM[corner] if path not in present)
    packages = []
    for package, paths in CCS.items():
        if valid.issuperset(paths):
            packages.append(package)
        elif present.intersection(paths):
            missing.extend(path for path in paths if path not in present)
    # The default STA flow uses standard corners even on a lite installation.
    if "sta.signoff" in params or "sta.liberty" in params:
        missing.extend(missing_signoff(pdk, project_sta(pdk, params)))
    missing = list(dict.fromkeys(missing))
    tier = missing_tier(missing)
    return ProfileReport(
        detected,
        available,
        ["ics55-9t-ccs"] if len(packages) == len(CCS) else [],
        packages,
        list(map(str, missing)),
        sorted(map(str, invalid)),
        tier.missing_pdk_tier if tier else None,
        tier.install_hint if tier else None,
    )
