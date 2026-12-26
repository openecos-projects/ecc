"""The PDK's signoff and finishing assets: KLayout DRC/density/antenna/LVS decks,
filler/sealring scripts, CDL netlists and IO bondpad views."""

from collections.abc import Mapping
from pathlib import Path
from typing import TypedDict

from chipcompiler.utility.path import optional_path

#: Optional scalar signoff path fields and their override-validation labels.
SIGNOFF_OPTIONAL_PATH_LABELS: dict[str, str] = {
    "klayout_drc_deck": "PDK KLayout DRC deck not found",
    "klayout_density_deck": "PDK KLayout density deck not found",
    "klayout_antenna_deck": "PDK KLayout antenna deck not found",
    "klayout_lvs_deck": "PDK KLayout LVS deck not found",
    "klayout_filler_script": "PDK KLayout filler script not found",
    "klayout_sealring_script": "PDK KLayout sealring script not found",
    "bondpad_lef": "PDK bondpad LEF not found",
    "bondpad_gds": "PDK bondpad GDS not found",
}

#: Signoff path fields resolved relative to ``pdk_root`` in ``[pdk]`` overrides.
SIGNOFF_CONTENT_PATH_FIELDS: frozenset[str] = frozenset((*SIGNOFF_OPTIONAL_PATH_LABELS, "cdl"))


class SignoffFields(TypedDict):
    """The signoff fields of a :class:`~chipcompiler.data.pdk.PDK`."""

    klayout_drc_deck: Path | None
    klayout_density_deck: Path | None
    klayout_antenna_deck: Path | None
    klayout_lvs_deck: Path | None
    klayout_filler_script: Path | None
    klayout_sealring_script: Path | None
    cdl: list[Path]
    bondpad_lef: Path | None
    bondpad_gds: Path | None


def external_signoff_fields(data: Mapping[str, object]) -> SignoffFields:
    """Extract optional signoff/finishing fields from an external PDK JSON mapping."""
    return {
        "klayout_drc_deck": optional_path(str(data.get("klayout_drc_deck", ""))),
        "klayout_density_deck": optional_path(str(data.get("klayout_density_deck", ""))),
        "klayout_antenna_deck": optional_path(str(data.get("klayout_antenna_deck", ""))),
        "klayout_lvs_deck": optional_path(str(data.get("klayout_lvs_deck", ""))),
        "klayout_filler_script": optional_path(str(data.get("klayout_filler_script", ""))),
        "klayout_sealring_script": optional_path(str(data.get("klayout_sealring_script", ""))),
        "cdl": [Path(str(entry)) for entry in _list(data.get("cdl", []))],
        "bondpad_lef": optional_path(str(data.get("bondpad_lef", ""))),
        "bondpad_gds": optional_path(str(data.get("bondpad_gds", ""))),
    }


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"PDK cdl must be a list of paths, not {type(value).__name__}")
    return value


def ics55_v2_signoff_paths(resolved_root: Path) -> SignoffFields:
    """Probe ICS55 v2 signoff/finishing assets under *resolved_root*.

    Missing files resolve to ``None`` (or are omitted from ``cdl``) so older
    ICS55 checkouts without KLayout signoff decks still instantiate cleanly;
    enabled post-harden steps fail closed at runtime when a required asset is
    absent.
    """
    stdcell_dir = resolved_root / "IP" / "STD_cell"
    cdl_candidates = [
        stdcell_dir / f"ICsprout55_SC9T_BASIC_{vt}" / "cdl" / f"ICsprout55_9T{vt}_basic.cdl"
        for vt in ("SVT", "LVT", "HVT", "ULVT")
    ]
    cdl_candidates.append(resolved_root / "IP" / "IO" / "cdl" / "IC055L_GPIO3P3V_CDG.cdl")

    def _if_file(relative: Path) -> Path | None:
        candidate = resolved_root / relative
        return candidate if candidate.is_file() else None

    return {
        "klayout_drc_deck": _if_file(Path("pv/klayout/drc/ics55.drc")),
        "klayout_density_deck": _if_file(Path("pv/klayout/drc/ics55_density.drc")),
        "klayout_antenna_deck": _if_file(Path("pv/klayout/drc/ics55_ant.drc")),
        "klayout_lvs_deck": _if_file(Path("pv/klayout/lvs/ics55.lvs")),
        "klayout_filler_script": _if_file(Path("pv/klayout/scripts/filler.rb")),
        "klayout_sealring_script": _if_file(Path("pv/klayout/scripts/sealring.py")),
        "cdl": [path for path in cdl_candidates if path.is_file()],
        "bondpad_lef": (
            _if_file(Path("IP/IO/lef/IC055L_PAD_1P6M_5IM_T4M2.lef"))
            or _if_file(Path("IP/IO/lef/ics55_bondpad.lef"))
        ),
        "bondpad_gds": _if_file(Path("IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds")),
    }
