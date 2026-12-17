"""ICS55 v2 installation requirements, separate from the libraries fed to synthesis."""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility.version import PDK_SCHEMA

from .model import PDK

_CONFIGS = Path(__file__).resolve().parents[2] / "tools/ecc/configs"

SCHEMA = PDK_SCHEMA
CORE = ("ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c")
STA = ("ss_v1p08_-40c", "ff_v1p32_125c")
EXTRA = (
    "ss_v0p9_-40c",
    "ss_v0p9_125c",
    "ss_v0p9_85c",
    "ss_v1p08_85c",
    "ff_v1p1_-40c",
    "ff_v1p1_125c",
    "ff_v1p1_85c",
    "ff_v1p32_85c",
    "tt_v1p0_25c",
    "tt_v1p0_85c",
    "tt_v1p2_85c",
)
CORNERS = {"lite": CORE, "standard": CORE + STA, "full": CORE + STA + EXTRA}
VARIANTS = ("HVT", "LVT", "SVT")


def liberty_path(vt: str, corner: str, model: str = "nldm") -> Path:
    return Path(
        f"IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/liberty/"
        f"ICsprout55_9T{vt}_{corner}_basic_{model}.lib"
    )


NLDM = {corner: tuple(liberty_path(vt, corner) for vt in VARIANTS) for corner in CORNERS["full"]}
CCS = {
    f"ics55-9t-ccs-{vt.lower()}-{process}": tuple(
        liberty_path(vt, corner, "ccs") for corner in NLDM if corner.startswith(process)
    )
    for vt in VARIANTS
    for process in ("ff", "ss", "tt")
}
_LITE = ("icsprout55-base", "ics55-9t-gds", "ics55-9t-nldm-core")
_STANDARD = (*_LITE, "ics55-9t-nldm-sta")
PROFILES = {
    "ics55-9t-lite": _LITE,
    "ics55-9t-standard": _STANDARD,
    "ics55-9t-full": (*_STANDARD, "ics55-9t-nldm-extra"),
}
_TIERS = {
    path.name: tier
    for tier, corners in (("core", CORE), ("sta", STA), ("extra", EXTRA))
    for corner in corners
    for path in NLDM[corner]
}
_TIERS.update({path.name: "ccs" for paths in CCS.values() for path in paths})


@dataclass(frozen=True)
class MissingTier:
    missing_pdk_tier: str
    missing_files: list[str]
    install_hint: str

    def __str__(self) -> str:
        files = ", ".join(self.missing_files)
        return f"{self.missing_pdk_tier} missing {files}. Run `{self.install_hint}`."


def missing_tier(paths: Iterable[Path]) -> MissingTier | None:
    """Report the first missing dependency and all affected paths, relative to the PDK."""
    files = list(paths)
    for path in files:
        tier = _TIERS.get(path.name)
        if tier:
            package = "ccs" if tier == "ccs" else f"nldm-{tier}"
            add = {"core": "lite", "sta": "standard"}.get(tier, tier)
            return MissingTier(
                f"ics55-9t-{package}", list(map(str, files)), f"ecosup pdk add {add}"
            )
    return None


def require_installed_liberty(paths: Iterable[str | Path]) -> None:
    """Check only selected 9T models. Other PDKs and macro files have their own checks."""
    # /IP/... is an unexpanded template path. Only probe resolved paths here.
    missing = missing_tier(
        path
        for path in map(Path, paths)
        if path.name in _TIERS and not path.is_relative_to("/IP") and not path.is_file()
    )
    if missing:
        raise ValueError(str(missing))


def rcx_paths(pdk: PDK) -> list[Path]:
    from chipcompiler.data.workspace.tool_configs import tool_config

    rcx = tool_config(_CONFIGS, "rcx_ecc.json", pdk)
    return [
        Path(corner[key])
        for corner in rcx["corners"]
        for key in ("process_file", "itf_file", "captab_file")
        if corner.get(key)
    ]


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
    return [
        path.relative_to(pdk.root) if path.is_relative_to(pdk.root) else path
        for path in dict.fromkeys(paths)
        if path.name in _TIERS and not (pdk.root / path).is_file()
    ]


def inspect_profile(
    pdk: PDK, profile: str, *, params: dict, check_hashes: bool = False
) -> ProfileReport:
    """Detect cumulative NLDM coverage and independently installed CCS packages."""
    root = pdk.root
    assert root is not None
    base = [*pdk.lefs, *pdk.gds, *rcx_paths(pdk)]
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
