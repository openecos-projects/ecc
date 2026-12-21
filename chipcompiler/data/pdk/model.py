"""The PDK model: its fields, overrides and validation."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from chipcompiler.utility.path import optional_path, path_list

from .signoff import (
    SIGNOFF_CONTENT_PATH_FIELDS,
    SIGNOFF_OPTIONAL_PATH_LABELS,
)

logger = logging.getLogger(__name__)

#: Default ABC output load (fF) when the PDK does not declare one.
DEFAULT_ABC_LOAD = 0.015

VIEW_FIELDS = {"tech", "lefs", "libs", "gds"}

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
        if "cdl" in configured:
            errors.extend(
                f"PDK CDL file not found: {path}" for path in self.cdl if not path.is_file()
            )
        if self.config_variant == "ics55-v2" and missing:
            from .profile_catalog import missing_tier

            if tier := missing_tier(path for path in self.libs if path in missing):
                errors.append(f"{tier.missing_pdk_tier}. Run `{tier.install_hint}`.")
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
    result._configured_views = pdk._configured_views | (VIEW_FIELDS & overrides.keys())
    return result
