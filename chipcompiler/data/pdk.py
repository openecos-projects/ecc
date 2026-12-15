#!/usr/bin/env python

import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from chipcompiler.data.pdk_signoff import (
    SIGNOFF_CONTENT_PATH_FIELDS,
    SIGNOFF_OPTIONAL_PATH_LABELS,
    external_signoff_fields,
    ics55_v2_signoff_paths,
)
from chipcompiler.utility.path import optional_path, path_list

logger = logging.getLogger(__name__)


#: Default ABC output load (fF) when the PDK does not declare one.
DEFAULT_ABC_LOAD = 0.015

_VIEW_FIELDS = {"tech", "lefs", "libs", "gds"}

# ICS55 IO Liberty views whose rise delay/transition tables still carry
# ~200 ns values; the PDK corrected only the SS/125 C, TT/25 C and FF/0 C
# views. Each maps to the corrected view of the same process corner.
_ICS55_INVALID_IO_LIBS = {
    "ICSIOA_N55_3P3_ss_1p08_2p97_m40c.lib": "ICSIOA_N55_3P3_ss_1p08_2p97_125c.lib",
    "ICSIOA_N55_3P3_ff_1p32_3p63_125c.lib": "ICSIOA_N55_3P3_ff_1p32_3p63v_0c.lib",
    "ICSIOA_N55_3P3_ff_1p32_3p63_m40c.lib": "ICSIOA_N55_3P3_ff_1p32_3p63v_0c.lib",
}


def invalid_io_liberty_errors(paths: Iterable[str | Path]) -> list[str]:
    """Return one error per ICS55 IO Liberty view with known-bad timing tables."""
    return [
        f"ICS55 IO liberty has invalid rise timing tables: {path}; use {replacement} instead"
        for path in paths
        if (replacement := _ICS55_INVALID_IO_LIBS.get(Path(path).name))
    ]


@dataclass
class PDK:
    """
    Dataclass for PDK information
    """

    name: str = ""  # pdk name
    version: str = ""  # pdk version
    root: Path | None = None  # resolved pdk root path
    tech: Path | None = None  # pdk tech lef file
    lefs: list[Path] = field(default_factory=list[Path])  # pdk lef files
    libs: list[Path] = field(default_factory=list[Path])  # pdk liberty files
    mapping_file: Path | None = None  # pdk mapping file
    gds: list[Path] = field(default_factory=list[Path])  # std-cell / IO GDS libraries
    corners: list = field(default_factory=list)
    sdc: Path | None = None  # pdk sdc file
    spef: Path | None = None  # pdk spef file
    site_core: str = ""  # core site
    site_io: str = ""  # io site
    site_corner: str = ""  # corner site
    tap_cell: str = ""  # tap cell
    end_cap: str = ""  # end cap
    buffers: list[str] = field(default_factory=list[str])  # buffers
    # Relative drive strength per buffer master, for DreamPlace's candidate
    # buffering table. Empty means the PDK declares none, and the backend
    # refuses candidate buffering rather than guessing from cell names.
    buffer_drive_strengths: dict[str, float] = field(default_factory=dict[str, float])
    fillers: list[str] = field(default_factory=list[str])  # fillers
    tie_high_cell: str = ""
    tie_low_cell: str = ""
    dont_use: list[str] = field(default_factory=list[str])  # don't use cell list
    abc_driver_cell: str = ""  # ABC driving cell
    abc_load: float = DEFAULT_ABC_LOAD  # ABC output load (fF)
    sdc_load: float = 0.0  # output load (pF) for generated SDC; 0 omits set_load
    # Masters for Yosys's $_DLATCH_*_ primitives, keyed by primitive name
    # (e.g. "$_DLATCH_N_"); empty for PDKs without a dedicated latch mapping.
    # Output pins and each cell's enable input are resolved from the loaded
    # Liberty in Tcl (the enable is the input left over once the roles below
    # are accounted for); only those roles are PDK-level facts.
    latch_cells: dict[str, str] = field(default_factory=dict)
    # Roles: "data", "reset" (_NN0_/_PN0_), "set" (_NN1_/_PN1_).
    latch_pins: dict[str, str] = field(default_factory=dict)
    inverter_cell: str = ""  # inverter master used by latch/tie techmaps
    tbuf_cell: str = ""  # tri-state buffer master for $_TBUF_
    tbuf_pins: dict[str, str] = field(default_factory=dict)  # role: "data"
    klayout_drc_deck: Path | None = None
    klayout_density_deck: Path | None = None
    klayout_antenna_deck: Path | None = None
    klayout_lvs_deck: Path | None = None
    klayout_filler_script: Path | None = None
    klayout_sealring_script: Path | None = None
    cdl: list[Path] = field(default_factory=list[Path])
    bondpad_lef: Path | None = None
    bondpad_gds: Path | None = None

    def __post_init__(self) -> None:
        # Readiness checks revalidate the resolved PDK without the original overrides.
        self._configured_views: set[str] = set()
        self.root = optional_path(self.root)
        self.tech = optional_path(self.tech)
        self.lefs = path_list(self.lefs)
        self.libs = path_list(self.libs)
        self.mapping_file = optional_path(self.mapping_file)
        self.gds = path_list(self.gds)
        self.sdc = optional_path(self.sdc)
        self.spef = optional_path(self.spef)
        self.klayout_drc_deck = optional_path(self.klayout_drc_deck)
        self.klayout_density_deck = optional_path(self.klayout_density_deck)
        self.klayout_antenna_deck = optional_path(self.klayout_antenna_deck)
        self.klayout_lvs_deck = optional_path(self.klayout_lvs_deck)
        self.klayout_filler_script = optional_path(self.klayout_filler_script)
        self.klayout_sealring_script = optional_path(self.klayout_sealring_script)
        self.cdl = path_list(self.cdl)
        self.bondpad_lef = optional_path(self.bondpad_lef)
        self.bondpad_gds = optional_path(self.bondpad_gds)

    @property
    def config_variant(self) -> str:
        """Key for `configs/pdk/<config_variant>/` overrides; empty when unversioned."""
        return f"{self.name}-{self.version}" if self.name and self.version else ""

    def _requires_gds(self, configured: set[str]) -> bool:
        configured = self._configured_views | configured
        if (
            self.name == "ics55"
            and {"tech", "lefs", "libs"} <= configured
            and "gds" not in configured
        ):
            return False
        return bool(self.gds) or (self.name == "ics55" and self.version in {"v1", "v2"})

    def missing_files(self, configured_fields: Iterable[str] = ()) -> list[Path]:
        """Declared technology and cell views missing from this installation."""
        configured = set(configured_fields)
        paths = ([self.tech] if self.tech else []) + self.lefs + self.libs
        if self._requires_gds(configured):
            paths.extend(self.gds)
        paths.extend(
            path
            for key in _OPTIONAL_PATH_LABELS
            if key in configured and (path := getattr(self, key)) is not None
        )
        return [path for path in paths if not path.is_file()]

    def validate(self, configured_fields: Iterable[str] = (), *, check_gds: bool = True) -> None:
        """Check the effective PDK after whole-field overrides have been applied."""
        errors = []
        if self.root and not self.root.is_dir():
            errors.append(f"PDK root directory not found: {self.root}")
        configured = set(configured_fields)
        missing = set(self.missing_files(configured))

        def display(path: Path, field_name: str) -> Path:
            if self.root and path.is_relative_to(self.root) and field_name not in configured:
                return path.relative_to(self.root)
            return path

        if not self.tech:
            errors.append("PDK tech LEF is missing")
        elif self.tech in missing:
            errors.append(f"PDK tech LEF not found: {display(self.tech, 'tech')}")
        if check_gds and not self.gds and self._requires_gds(configured):
            errors.append("PDK has no GDS files")
        if all(path in missing for path in self.lefs):
            errors.append("PDK has no LEF files")
        if all(path in missing for path in self.libs):
            errors.append("PDK has no liberty files")
        for field_name, paths, label in (
            ("lefs", self.lefs, "LEF"),
            ("libs", self.libs, "liberty file"),
            ("gds", self.gds if check_gds else [], "GDS file"),
        ):
            for path in paths:
                if path in missing:
                    errors.append(f"PDK {label} not found: {display(path, field_name)}")
        for key, label in _OPTIONAL_PATH_LABELS.items():
            path = getattr(self, key)
            if path in missing:
                errors.append(f"{label}: {path}")
        errors.extend(invalid_io_liberty_errors(self.libs))
        _raise_pdk_validation_error(errors)


def _raise_pdk_validation_error(errors: list) -> None:
    if errors:
        msg = "PDK validation failed:\n  " + "\n  ".join(errors)
        logger.error(msg)
        raise ValueError(msg)


_DEFAULT_PDK = PDK()
_PROTECTED_FIELDS = {"name", "version"}

# Fields whose values are filesystem paths, derived from the dataclass
# annotations so CLI path resolution and override validation stay in sync
# with the field definitions.
PATH_SCALAR_FIELDS = {f.name for f in fields(PDK) if f.type == Path | None}
PATH_LIST_FIELDS = {f.name for f in fields(PDK) if f.type == list[Path]}
STRING_LIST_FIELDS = {f.name for f in fields(PDK) if f.type == list[str]}

# Path fields holding PDK content: relative override values resolve against
# the PDK root. sdc/spef are design data and stay project-relative; root is
# the resolution anchor itself.
PDK_CONTENT_PATH_FIELDS = {
    "tech",
    "lefs",
    "libs",
    "mapping_file",
    "gds",
    *SIGNOFF_CONTENT_PATH_FIELDS,
}

# Optional paths become validation requirements when supplied as overrides.
_OPTIONAL_PATH_LABELS = {
    "mapping_file": "PDK mapping file not found",
    "sdc": "PDK SDC file not found",
    "spef": "PDK SPEF file not found",
    **SIGNOFF_OPTIONAL_PATH_LABELS,
}


def apply_pdk_overrides(pdk: PDK, overrides: dict) -> PDK:
    """
    Apply field overrides to a PDK instance via whole-field replacement.

    Args:
        pdk: Base PDK instance
        overrides: Mapping of field names to new values

    Returns:
        New PDK instance with overrides applied

    Raises:
        ValueError: If unknown fields or type-invalid values are provided
    """
    if not overrides:
        return pdk

    all_fields = {f.name for f in fields(PDK)}
    # root is rejected below with its own guidance; keep it out of the
    # advertised set so the error matches the actual contract.
    overridable = sorted(all_fields - _PROTECTED_FIELDS - {"root"})
    unknown = sorted(set(overrides) - all_fields)

    if unknown:
        raise ValueError(
            f"unknown PDK override fields: {unknown}; valid overridable fields: {overridable}"
        )

    protected = sorted(set(overrides) & _PROTECTED_FIELDS)
    if protected:
        raise ValueError(
            f"PDK override fields {protected} cannot be overridden; "
            "use the appropriate built-in PDK name instead"
        )

    # root names the tree every other path field is resolved against; letting
    # an override retarget it after PDK construction would mix default content
    # paths from one tree with a root pointing at another.
    if "root" in overrides:
        raise ValueError("PDK override 'root' cannot be overridden; set pdk.root in [pdk] instead")

    for key, value in overrides.items():
        default = getattr(_DEFAULT_PDK, key)
        if isinstance(default, list):
            ok, kind = isinstance(value, list), "a list"
        elif isinstance(default, dict):
            ok, kind = isinstance(value, dict), "a dict"
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            kind = "a number"
        else:
            ok, kind = isinstance(value, str), "a string"
        if not ok:
            raise ValueError(f"PDK override '{key}' must be {kind}, got {type(value).__name__}")
        # Path-list elements hit Path() in __post_init__; cell-name list
        # elements are written verbatim into generated tool configs. Reject
        # non-strings here with ValueError instead of escaping replace() as
        # TypeError or reaching tool input.
        if key in PATH_LIST_FIELDS | STRING_LIST_FIELDS and isinstance(value, list):
            for index, element in enumerate(value):
                if not isinstance(element, str):
                    raise ValueError(
                        f"PDK override '{key}' elements must be strings, "
                        f"got {type(element).__name__} at index {index}"
                    )

    result = replace(pdk, **overrides)
    result._configured_views = pdk._configured_views | (_VIEW_FIELDS & overrides.keys())
    return result


def PDK_EXTERNAL(pdk_config: str | Path, pdk_name: str = "") -> PDK:
    data = _read_external_pdk_config(pdk_config)
    return _pdk_from_external_config(data, pdk_name)


def _read_external_pdk_config(pdk_config: str | Path) -> dict:
    with open(pdk_config, encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("external PDK JSON must be an object")
    return data


def _pdk_from_external_config(data: dict, pdk_name: str = "") -> PDK:
    requested_name = (pdk_name or "").strip()
    config_name = str(data.get("name", "")).strip()
    if requested_name and config_name and requested_name.lower() != config_name.lower():
        raise ValueError(
            f"PDK name mismatch: command line pdk={requested_name}, pdk_json.name={config_name}"
        )

    return PDK(
        name=config_name or requested_name,
        version=str(data.get("version", "")),
        root=optional_path(str(data.get("root", ""))),
        tech=optional_path(str(data.get("tech", ""))),
        lefs=data.get("lefs", []),
        libs=data.get("libs", []),
        mapping_file=optional_path(str(data.get("mapping_file", ""))),
        gds=data.get("gds", []),
        corners=data.get("corners", []),
        sdc=optional_path(str(data.get("sdc", ""))),
        spef=optional_path(str(data.get("spef", ""))),
        site_core=str(data.get("site_core", "")),
        site_io=str(data.get("site_io", "")),
        site_corner=str(data.get("site_corner", "")),
        tap_cell=str(data.get("tap_cell", "")),
        end_cap=str(data.get("end_cap", "")),
        buffers=data.get("buffers", []),
        fillers=data.get("fillers", []),
        tie_high_cell=str(data.get("tie_high_cell", "")),
        tie_low_cell=str(data.get("tie_low_cell", "")),
        dont_use=data.get("dont_use", []),
        abc_driver_cell=str(data.get("abc_driver_cell", "")),
        abc_load=float(data.get("abc_load", DEFAULT_ABC_LOAD)),
        sdc_load=float(data.get("sdc_load", 0.0)),
        buffer_drive_strengths={
            str(master): float(strength)
            for master, strength in dict(data.get("buffer_drive_strengths", {})).items()
        },
        latch_cells=data.get("latch_cells", {}),
        latch_pins=data.get("latch_pins", {}),
        inverter_cell=str(data.get("inverter_cell", "")),
        tbuf_cell=str(data.get("tbuf_cell", "")),
        tbuf_pins=data.get("tbuf_pins", {}),
        **external_signoff_fields(data),
    )


#: PDKs with a built-in profile. The CLI accepts these names; ``_builtin_pdk``
#: resolves one of them to its profile.
BUILTIN_PDK_NAMES = frozenset({"ics55", "sg13g2"})


def _builtin_pdk(pdk_name: str, pdk_root: str | Path = "") -> PDK | None:
    if pdk_name == "ics55":
        return PDK_ICS55(pdk_root=pdk_root)
    if pdk_name == "sg13g2":
        return PDK_SG13G2(pdk_root=pdk_root)
    return None


def _merge_builtin_pdk_with_external_config(
    builtin: PDK,
    external: PDK,
    data: dict,
) -> PDK:
    """Overlay only explicitly configured external fields on a built-in PDK."""
    configured = {field.name for field in fields(PDK)} & set(data)
    configured -= {"name", "root"}
    result = replace(builtin, **{field: getattr(external, field) for field in configured})
    result._configured_views = _VIEW_FIELDS & configured
    return result


def get_pdk(
    pdk_name: str,
    pdk_root: str | Path = "",
    pdk_config: str | Path = "",
    overrides: dict | None = None,
    *,
    validate: bool = True,
) -> PDK:
    """
    Return the PDK instance based on the given pdk name.
    """
    pdk_name_normalized = (pdk_name or "").strip().lower()
    if pdk_config:
        external_data = _read_external_pdk_config(pdk_config)
        external_pdk = _pdk_from_external_config(
            data=external_data,
            pdk_name=pdk_name_normalized,
        )
        builtin = _builtin_pdk(
            external_pdk.name.lower(),
            pdk_root=external_pdk.root or pdk_root,
        )
        pdk = (
            _merge_builtin_pdk_with_external_config(builtin, external_pdk, external_data)
            if builtin is not None
            else external_pdk
        )
    else:
        # A PDK with no built-in entry is still rooted somewhere. Keep that root
        # so its own `ecc-configs/` tool overrides and PDK-relative content paths
        # resolve the way a built-in PDK's do. Only the root the caller resolved
        # is used; ECC_PDK_ROOT is read at the CLI boundary, not here.
        external_root = str(pdk_root).strip()
        pdk = _builtin_pdk(pdk_name_normalized, pdk_root=pdk_root) or PDK(
            name=pdk_name_normalized,
            root=Path(external_root).expanduser().resolve() if external_root else None,
        )
    overrides = overrides or {}
    pdk = apply_pdk_overrides(pdk, overrides)
    if validate:
        pdk.validate(overrides)
        if "cdl" in overrides:
            cdl_errors = [
                f"PDK CDL file not found: {path}" for path in pdk.cdl if not path.is_file()
            ]
            _raise_pdk_validation_error(cdl_errors)
    return pdk


def _ics55_release(resolved_root: Path) -> str:
    """Read the ICS55 data-format release from `<root>/VERSION`; absent means v1."""
    version_path = resolved_root / "VERSION"
    if not version_path.is_file():
        return "v1"
    marker = version_path.read_text(encoding="utf-8").strip()
    if marker in ("ics55-v1", "ics55-v2"):
        return marker.removeprefix("ics55-")
    raise ValueError(f"unrecognized ICS55 VERSION marker: {marker!r} ({version_path})")


def PDK_ICS55(pdk_root: str | Path = "") -> PDK:
    root = Path(__file__).resolve().parents[2]
    default_pdk_root = root.parent / "pdk" / "icsprout55-pdk"

    # Resolve: explicit arg > env var > default
    root_text = (
        str(pdk_root).strip() or os.environ.get("ECC_PDK_ROOT", "").strip() or str(default_pdk_root)
    )
    resolved_root = Path(root_text).expanduser().resolve()
    release = _ics55_release(resolved_root)
    return _PDK_ICS55_V1(resolved_root) if release == "v1" else _PDK_ICS55_V2(resolved_root)


def _PDK_ICS55_V1(resolved_root: Path) -> PDK:
    stdcell_dir = resolved_root / "IP" / "STD_cell" / "ics55_LLSC_H7C_V1p10C100"

    tech_path = resolved_root / "prtech" / "techLEF" / "N551P6M_ecos.lef"
    lef_paths = [
        stdcell_dir / "ics55_LLSC_H7CR" / "lef" / "ics55_LLSC_H7CR_ecos.lef",
        stdcell_dir / "ics55_LLSC_H7CL" / "lef" / "ics55_LLSC_H7CL_ecos.lef",
        stdcell_dir / "ics55_LLSC_H7CH" / "lef" / "ics55_LLSC_H7CH_ecos.lef",
    ]
    lib_paths = [
        (
            stdcell_dir
            / "ics55_LLSC_H7CR"
            / "liberty"
            / "ics55_LLSC_H7CR_ss_rcworst_1p08_125_nldm.lib"
        ),
        (
            stdcell_dir
            / "ics55_LLSC_H7CL"
            / "liberty"
            / "ics55_LLSC_H7CL_ss_rcworst_1p08_125_nldm.lib"
        ),
        (
            stdcell_dir
            / "ics55_LLSC_H7CH"
            / "liberty"
            / "ics55_LLSC_H7CH_ss_rcworst_1p08_125_nldm.lib"
        ),
    ]
    mapping_path = resolved_root / "techfile" / "icsprout55.layermap"
    mapping_file = mapping_path if mapping_path.is_file() else None
    gds_paths = [
        stdcell_dir / cell_lib / "gds" / f"{cell_lib}.gds"
        for cell_lib in ("ics55_LLSC_H7CR", "ics55_LLSC_H7CL", "ics55_LLSC_H7CH")
    ]
    gds_paths.append(
        resolved_root
        / "IP"
        / "IO"
        / "ICsprout_55LLULP1233_IO_251013"
        / "gds"
        / "ICSIOA_N55_3P3_1P6M1TM.gds"
    )
    corners = [
        {"name": "TYPICAL", "temperature": [25], "spef_file": "./TYP.spef"},
        {"name": "RCbest", "temperature": [-40, 125], "spef_file": "./RCbest.spef"},
        {"name": "RCworst", "temperature": [-40, 125], "spef_file": "./RCworst.spef"},
        {"name": "Cbest", "temperature": [-40, 125], "spef_file": "./Cbest.spef"},
        {"name": "Cworst", "temperature": [-40, 125], "spef_file": "./Cworst.spef"},
    ]

    return PDK(
        name="ics55",
        version="v1",
        root=resolved_root,
        tech=tech_path,
        lefs=lef_paths,
        libs=lib_paths,
        mapping_file=mapping_file,
        gds=gds_paths,
        corners=corners,
        site_core="core7",
        site_io="core7",
        site_corner="core7",
        tap_cell="FILLTAPH7R",
        end_cap="FILLTAPH7R",
        buffers=["BUFX8H7L", "BUFX12H7L", "BUFX16H7L", "BUFX20H7L"],
        buffer_drive_strengths={
            "BUFX8H7L": 8.0,
            "BUFX12H7L": 12.0,
            "BUFX16H7L": 16.0,
            "BUFX20H7L": 20.0,
        },
        fillers=[
            "FILLER64H7R",
            "FILLER32H7R",
            "FILLER16H7R",
            "FILLER8H7R",
            "FILLER4H7R",
            "FILLER2H7R",
            "FILLER1H7R",
        ],
        tie_high_cell="TIEHIH7R",
        tie_low_cell="TIELOH7R",
        abc_driver_cell="BUFX0P5H7R",
        # ABC uses fF; SDC uses pF. Values are passed through without unit conversion.
        abc_load=200.0,  # 200 fF = 0.2 pF, matching sdc_load below.
        sdc_load=0.2,
        dont_use=[
            # Include scan variants and ESDFFQ cells missing from the H7CH cold Liberty view.
            "*DFFSRQX*",
            "DFFSRX*",
            "ESDFFQX*",
            "*AO222*",
            "*2BB2*",
            "*AOI222*",
            "*AOI33*",
            "*OA222*",
            "*OAI222*",
            "*OAI33*",
            "*NOR4*",
            "ICG*",
        ],
        latch_cells={
            "$_DLATCH_N_": "LATLX1H7L",
            "$_DLATCH_P_": "LATHX1H7L",
            "$_DLATCH_NN0_": "LATLRX1H7L",
            "$_DLATCH_NN1_": "LATLSX1H7L",
            "$_DLATCH_PN0_": "LATHRX1H7L",
            "$_DLATCH_PN1_": "LATHSX1H7L",
        },
        latch_pins={"data": "D", "reset": "RN", "set": "SN"},
        inverter_cell="INVX1H7L",
        tbuf_cell="TBUFX1H7L",
        tbuf_pins={"data": "A"},
    )


def _PDK_ICS55_V2(resolved_root: Path) -> PDK:
    stdcell_dir = resolved_root / "IP" / "STD_cell"
    variants = ("SVT", "LVT", "HVT")

    tech_path = resolved_root / "prtech" / "techLEF" / "N551P6M_ecos.lef"
    lef_paths = [
        stdcell_dir / f"ICsprout55_SC9T_BASIC_{vt}" / "lef" / f"ICsprout55_9T{vt}_basic.lef"
        for vt in variants
    ]
    lib_paths = [
        stdcell_dir
        / f"ICsprout55_SC9T_BASIC_{vt}"
        / "liberty"
        / f"ICsprout55_9T{vt}_ss_v1p08_125c_basic_nldm.lib"
        for vt in variants
    ]
    mapping_path = resolved_root / "techfile" / "icsprout55.layermap"
    mapping_file = mapping_path if mapping_path.is_file() else None
    gds_paths = [
        stdcell_dir / f"ICsprout55_SC9T_BASIC_{vt}" / "gds" / f"ICsprout55_9T{vt}_basic.gds"
        for vt in variants
    ]
    gds_paths.extend(
        [
            resolved_root / "IP" / "IO" / "gds" / "IC055L_GPIO3P3V_CDG_6M_0901.gds",
            resolved_root / "IP" / "IO" / "gds" / "IC055L_PAD_1P6M_5IM_T4M2.gds",
        ]
    )
    corners = [
        {"name": "TYPICAL", "temperature": [25], "spef_file": "./TYP.spef"},
        {"name": "RCbest", "temperature": [-40, 125], "spef_file": "./RCbest.spef"},
        {"name": "RCworst", "temperature": [-40, 125], "spef_file": "./RCworst.spef"},
        {"name": "Cbest", "temperature": [-40, 125], "spef_file": "./Cbest.spef"},
        {"name": "Cworst", "temperature": [-40, 125], "spef_file": "./Cworst.spef"},
    ]

    return PDK(
        name="ics55",
        version="v2",
        root=resolved_root,
        tech=tech_path,
        lefs=lef_paths,
        libs=lib_paths,
        mapping_file=mapping_file,
        gds=gds_paths,
        corners=corners,
        site_core="SC9T_site",
        site_io="IOSite",
        site_corner="CornerSite",
        tap_cell="TAPX1_9TSVT",
        # Preserve the row-edge tap placement policy; this is not a dedicated endcap.
        end_cap="TAPX1_9TSVT",
        buffers=["BUFX8_9TLVT", "BUFX12_9TLVT", "BUFX16_9TLVT", "BUFX24_9TLVT"],
        buffer_drive_strengths={
            "BUFX8_9TLVT": 8.0,
            "BUFX12_9TLVT": 12.0,
            "BUFX16_9TLVT": 16.0,
            "BUFX24_9TLVT": 24.0,
        },
        fillers=[
            "FILL32_9TSVT",
            "FILL16_9TSVT",
            "FILL8_9TSVT",
            "FILL4_9TSVT",
            "FILL2_9TSVT",
            "FILL1_9TSVT",
        ],
        tie_high_cell="TIEHIX1_9TSVT",
        tie_low_cell="TIELOX1_9TSVT",
        abc_driver_cell="BUFX0P5_9TSVT",
        # ABC uses fF; SDC uses pF. Values are passed through without unit conversion.
        abc_load=200.0,  # 200 fF = 0.2 pF, matching sdc_load below.
        sdc_load=0.2,
        dont_use=[
            # v2 BENC LEF MET1/MET2 disagree with Liberty M1/M2.
            "BENCX*",
            "DFFSRQX*",
            "DFFSRX*",
            "*AO222*",
            "*2BB2*",
            "*AOI222*",
            "*AOI33*",
            "*OA222*",
            "*OAI222*",
            "*OAI33*",
            "*NOR4*",
            "ICG*",
        ],
        latch_cells={
            "$_DLATCH_N_": "LATNQX1_9TLVT",
            "$_DLATCH_P_": "LATQX1_9TLVT",
            "$_DLATCH_NN0_": "LATNRNQX1_9TLVT",
            "$_DLATCH_NN1_": "LATNSNQX1_9TLVT",
            "$_DLATCH_PN0_": "LATRNQX1_9TLVT",
            "$_DLATCH_PN1_": "LATSNQX1_9TLVT",
        },
        latch_pins={"data": "D", "reset": "RN", "set": "SN"},
        inverter_cell="INVX1_9TLVT",
        tbuf_cell="TBUFX1_9TLVT",
        tbuf_pins={"data": "A"},
        **ics55_v2_signoff_paths(resolved_root),
    )


def PDK_SG13G2(pdk_root: str | Path = "") -> PDK:
    root_text = str(pdk_root).strip() or os.environ.get("ECC_PDK_ROOT", "").strip()
    resolved_root = Path(root_text).expanduser().resolve()

    tech_path = resolved_root / "libs.ref" / "sg13g2_stdcell" / "lef" / "sg13g2_tech.lef"
    lef_paths = [resolved_root / "libs.ref" / "sg13g2_stdcell" / "lef" / "sg13g2_stdcell.lef"]
    lib_paths = [
        (resolved_root / "libs.ref" / "sg13g2_stdcell" / "lib" / "sg13g2_stdcell_typ_1p20V_25C.lib")
    ]

    pdk = PDK(
        name="sg13g2",
        version="1.0",
        root=resolved_root,
        tech=tech_path,
        lefs=lef_paths,
        libs=lib_paths,
        site_core="CoreSite",
        buffers=["sg13g2_buf_1", "sg13g2_buf_2", "sg13g2_buf_4", "sg13g2_buf_8", "sg13g2_buf_16"],
        fillers=["sg13g2_fill_1", "sg13g2_fill_2", "sg13g2_decap_4", "sg13g2_decap_8"],
        tie_high_cell="sg13g2_tiehi",
        tie_low_cell="sg13g2_tielo",
        dont_use=["sg13g2_lgcp_1", "sg13g2_sighold", "sg13g2_slgcp_1", "sg13g2_dfrbp_2"],
    )

    return pdk
