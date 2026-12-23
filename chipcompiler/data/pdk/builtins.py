"""The built-in PDK profiles (ICS55 v2, SG13G2)."""

import os
from pathlib import Path

from chipcompiler.utility.version import PDK_SCHEMA

from .model import PDK
from .profile_catalog import CORE, liberty_path
from .signoff import ics55_v2_signoff_paths


def validate_ics55_marker(root: Path) -> None:
    """A release pin cannot override the data version declared on disk."""
    version_path = root / "VERSION"
    if not version_path.exists():
        # Unmarked 9T packages are validated against the same required views.
        return
    if not version_path.is_file():
        raise ValueError(f"expected a regular ICS55 VERSION file: {version_path}")
    marker = version_path.read_text(encoding="utf-8").strip()
    if marker != PDK_SCHEMA:
        raise ValueError(
            f"unrecognized ICS55 VERSION marker: {marker!r} ({version_path}), expected {PDK_SCHEMA}"
        )


def PDK_ICS55(pdk_root: str | Path = "") -> PDK:
    root = Path(__file__).resolve().parents[3]
    default_pdk_root = root.parent / "pdk" / "icsprout55-pdk"

    # Resolve: explicit arg > env var > default
    root_text = (
        str(pdk_root).strip() or os.environ.get("ECC_PDK_ROOT", "").strip() or str(default_pdk_root)
    )
    resolved_root = Path(root_text).expanduser().resolve()
    validate_ics55_marker(resolved_root)

    stdcell_dir = resolved_root / "IP" / "STD_cell"
    variants = ("SVT", "LVT", "HVT")

    tech_path = resolved_root / "prtech" / "techLEF" / "N551P6M_ecos.lef"
    lef_paths = [
        stdcell_dir / f"ICsprout55_SC9T_BASIC_{vt}" / "lef" / f"ICsprout55_9T{vt}_basic.lef"
        for vt in variants
    ]

    # Keep synthesis on MAX even when the installation has other corners.
    lib_paths = [resolved_root / liberty_path(vt, CORE[0]) for vt in variants]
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


def inspection_lefs(pdk: PDK) -> list[Path]:
    """Include optional IO geometry without adding pads to core-only flows."""
    paths = list(pdk.lefs)
    if pdk.config_variant == PDK_SCHEMA and pdk.root:
        paths.extend(sorted((pdk.root / "IP/IO/lef").glob("*.lef")))
    return list(dict.fromkeys(paths))
