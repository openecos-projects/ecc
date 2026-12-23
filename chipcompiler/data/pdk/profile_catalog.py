"""ICS55 v2 PDK profile catalog and missing-tier helpers (leaf module, zero PDK-model deps)."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility.version import PDK_SCHEMA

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
_CELL_DIRECTORIES = {
    "STD_cell": {f"ICsprout55_SC9T_BASIC_{vt}" for vt in VARIANTS},
    "IO": {"cdl", "gds", "lef", "liberty", "verilog"},
}


def validate_ics55_cell_paths(paths: Iterable[Path]) -> None:
    """Check vendor cell directories even when a workspace overrides the built-in views.

    User libraries, including hard macros, can live outside the two PDK cell trees.
    """
    for path in paths:
        parts = path.parts
        for i, part in enumerate(parts[:-3]):
            if part != "IP":
                continue
            tree, entry = parts[i + 1 : i + 3]
            if tree in _CELL_DIRECTORIES and entry not in _CELL_DIRECTORIES[tree]:
                raise ValueError(f"Expected an ICS55 9T {tree} view, found {path}")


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
