import json
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from chipcompiler.data.pdk import PDK, apply_pdk_overrides, get_pdk


def test_get_pdk_prefers_explicit_root_over_env(tmp_path, monkeypatch, minimal_ics55_pdk_factory):
    explicit_root = minimal_ics55_pdk_factory(tmp_path / "explicit")
    env_root = minimal_ics55_pdk_factory(tmp_path / "env")
    monkeypatch.setenv("ECC_PDK_ROOT", str(env_root))

    pdk = get_pdk(pdk_name="ics55", pdk_root=explicit_root)

    expected_root = explicit_root.resolve()
    assert isinstance(pdk.root, Path)
    assert isinstance(pdk.tech, Path)
    assert pdk.root == expected_root
    assert pdk.tech.is_relative_to(expected_root)
    assert all(isinstance(path, Path) for path in pdk.lefs + pdk.libs)
    assert all(path.is_relative_to(expected_root) for path in pdk.lefs + pdk.libs)


def test_get_pdk_uses_env_root(tmp_path, monkeypatch, minimal_ics55_pdk_factory):
    env_root = minimal_ics55_pdk_factory(tmp_path / "env")
    monkeypatch.setenv("ECC_PDK_ROOT", str(env_root))

    pdk = get_pdk(pdk_name="ics55", pdk_root="")

    assert pdk.root == env_root.resolve()


def test_get_pdk_defaults_to_the_pdk_beside_the_checkout(monkeypatch):
    # CI unpacks the PDK into ../pdk/icsprout55-pdk next to the repository.
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    checkout = Path(__file__).resolve().parents[2]

    pdk = get_pdk("ics55", validate=False)

    assert pdk.root == checkout.parent / "pdk" / "icsprout55-pdk"


def test_get_pdk_raises_on_missing_pdk_files(tmp_path):
    invalid_root = tmp_path / "broken_ics55"
    invalid_root.mkdir(parents=True, exist_ok=True)
    (invalid_root / "VERSION").write_text("ics55-v2\n")

    with pytest.raises(ValueError, match="PDK tech LEF not found"):
        get_pdk("ics55", pdk_root=str(invalid_root))


@pytest.mark.parametrize("cell", ["SDFFSRQX2H7H", "ESDFFQX1H7H"])
def test_ics55_v1_excludes_flip_flops_missing_from_a_liberty_corner(tmp_path, cell):
    from chipcompiler.data.pdk import PDK_ICS55

    (tmp_path / "VERSION").write_text("ics55-v1")
    pdk = PDK_ICS55(pdk_root=tmp_path)

    assert pdk.version == "v1"
    assert any(fnmatchcase(cell, pattern) for pattern in pdk.dont_use)


def test_pdk_ics55_detects_7t_layout_without_marker(tmp_path, minimal_ics55_pdk_factory):
    from chipcompiler.data.pdk import PDK_ICS55

    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55", release="v1")

    pdk = PDK_ICS55(pdk_root=pdk_root)

    (pdk_root / "VERSION").write_text("ics55-v1")
    assert pdk.version == "v1"
    assert pdk == PDK_ICS55(pdk_root=pdk_root)


@pytest.mark.parametrize("marker", [None, "ics55-v2"])
def test_pdk_ics55_resolves_9t_layout(tmp_path, minimal_ics55_pdk_factory, marker):
    from chipcompiler.data.pdk import PDK_ICS55

    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55", release="v2")
    if marker is None:
        (pdk_root / "VERSION").unlink()

    pdk = PDK_ICS55(pdk_root=pdk_root)

    resolved_root = pdk_root.resolve()
    stdcell_dir = resolved_root / "IP" / "STD_cell"
    expected = PDK(
        name="ics55",
        version="v2",
        root=resolved_root,
        tech=resolved_root / "prtech" / "techLEF" / "N551P6M_ecos.lef",
        lefs=[
            stdcell_dir / "ICsprout55_SC9T_BASIC_SVT" / "lef" / "ICsprout55_9TSVT_basic.lef",
            stdcell_dir / "ICsprout55_SC9T_BASIC_LVT" / "lef" / "ICsprout55_9TLVT_basic.lef",
            stdcell_dir / "ICsprout55_SC9T_BASIC_HVT" / "lef" / "ICsprout55_9THVT_basic.lef",
        ],
        libs=[
            stdcell_dir
            / "ICsprout55_SC9T_BASIC_SVT"
            / "liberty"
            / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib",
            stdcell_dir
            / "ICsprout55_SC9T_BASIC_LVT"
            / "liberty"
            / "ICsprout55_9TLVT_ss_v1p08_125c_basic_nldm.lib",
            stdcell_dir
            / "ICsprout55_SC9T_BASIC_HVT"
            / "liberty"
            / "ICsprout55_9THVT_ss_v1p08_125c_basic_nldm.lib",
        ],
        gds=[
            stdcell_dir / f"ICsprout55_SC9T_BASIC_{vt}" / "gds" / f"ICsprout55_9T{vt}_basic.gds"
            for vt in ("SVT", "LVT", "HVT")
        ]
        + [
            resolved_root / "IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds",
            resolved_root / "IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds",
        ],
        corners=[
            {"name": "TYPICAL", "temperature": [25], "spef_file": "./TYP.spef"},
            {"name": "RCbest", "temperature": [-40, 125], "spef_file": "./RCbest.spef"},
            {"name": "RCworst", "temperature": [-40, 125], "spef_file": "./RCworst.spef"},
            {"name": "Cbest", "temperature": [-40, 125], "spef_file": "./Cbest.spef"},
            {"name": "Cworst", "temperature": [-40, 125], "spef_file": "./Cworst.spef"},
        ],
        site_core="SC9T_site",
        site_io="IOSite",
        site_corner="CornerSite",
        tap_cell="TAPX1_9TSVT",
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
        abc_load=200.0,
        sdc_load=0.2,
        dont_use=[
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
        bondpad_gds=resolved_root / "IP" / "IO" / "gds" / "IC055L_PAD_1P6M_5IM_T4M2.gds",
    )

    assert pdk == expected


def test_pdk_ics55_unrecognized_version_marker_raises(tmp_path):
    from chipcompiler.data.pdk import PDK_ICS55

    pdk_root = tmp_path / "ics55"
    pdk_root.mkdir()
    (pdk_root / "VERSION").write_text("ics55-v3\n")

    with pytest.raises(ValueError, match="unrecognized ICS55 VERSION marker"):
        PDK_ICS55(pdk_root=pdk_root)


def test_get_pdk_sg13g2_prefers_explicit_root_over_env(
    tmp_path, monkeypatch, minimal_sg13g2_pdk_factory
):
    explicit_root = minimal_sg13g2_pdk_factory(tmp_path / "explicit")
    env_root = minimal_sg13g2_pdk_factory(tmp_path / "env")
    monkeypatch.setenv("ECC_PDK_ROOT", str(env_root))

    pdk = get_pdk("sg13g2", pdk_root=explicit_root)

    expected_root = explicit_root.resolve()
    assert isinstance(pdk.root, Path)
    assert isinstance(pdk.tech, Path)
    assert pdk.root == expected_root
    assert pdk.tech.is_relative_to(expected_root)
    assert all(isinstance(path, Path) for path in pdk.lefs + pdk.libs)
    assert all(path.is_relative_to(expected_root) for path in pdk.lefs + pdk.libs)


def test_get_pdk_sg13g2_uses_env_root(tmp_path, monkeypatch, minimal_sg13g2_pdk_factory):
    env_root = minimal_sg13g2_pdk_factory(tmp_path / "env")
    monkeypatch.setenv("ECC_PDK_ROOT", str(env_root))

    pdk = get_pdk("sg13g2")

    assert pdk.root == env_root.resolve()


def test_get_pdk_sg13g2_raises_on_missing_pdk_files(tmp_path, monkeypatch):
    invalid_root = tmp_path / "broken_sg13g2"
    invalid_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ECC_PDK_ROOT", str(invalid_root))

    with pytest.raises(ValueError, match="PDK tech LEF not found"):
        get_pdk("sg13g2")


def test_get_pdk_sg13g2_cell_config(tmp_path, monkeypatch, minimal_sg13g2_pdk_factory):
    pdk_root = minimal_sg13g2_pdk_factory(tmp_path / "sg13g2")
    monkeypatch.setenv("ECC_PDK_ROOT", str(pdk_root))

    pdk = get_pdk("sg13g2")

    assert pdk.name == "sg13g2"
    assert pdk.site_core == "CoreSite"
    assert pdk.tie_high_cell == "sg13g2_tiehi"
    assert pdk.tie_low_cell == "sg13g2_tielo"
    assert "sg13g2_buf_1" in pdk.buffers
    assert "sg13g2_fill_1" in pdk.fillers
    assert "sg13g2_lgcp_1" in pdk.dont_use


def test_get_pdk_sg13g2_case_insensitive(tmp_path, monkeypatch, minimal_sg13g2_pdk_factory):
    pdk_root = minimal_sg13g2_pdk_factory(tmp_path / "sg13g2")
    monkeypatch.setenv("ECC_PDK_ROOT", str(pdk_root))

    pdk = get_pdk("SG13G2")

    assert pdk.name == "sg13g2"


def test_apply_pdk_overrides_replaces_whole_field(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    overridden = apply_pdk_overrides(base_pdk, {"dont_use": ["ICG*"]})
    expected = replace(base_pdk, dont_use=["ICG*"])

    assert overridden == expected


def test_apply_pdk_overrides_nonexistent_optional_path_stays_pure(
    tmp_path, minimal_ics55_pdk_factory
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)
    missing_sdc = tmp_path / "missing.sdc"

    overridden = apply_pdk_overrides(base_pdk, {"sdc": str(missing_sdc)})

    assert overridden == replace(base_pdk, sdc=str(missing_sdc))


def test_apply_pdk_overrides_empty_dict_is_noop(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    overridden = apply_pdk_overrides(base_pdk, {})

    assert overridden is base_pdk


def test_apply_pdk_overrides_unknown_key_raises(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError) as exc_info:
        apply_pdk_overrides(base_pdk, {"dontuse": ["ICG*"]})

    error_msg = str(exc_info.value)
    assert "dontuse" in error_msg
    assert "valid overridable fields" in error_msg
    assert "dont_use" in error_msg
    assert "name" not in error_msg.split("valid overridable fields:")[-1]
    assert "version" not in error_msg.split("valid overridable fields:")[-1]
    assert "root" not in error_msg.split("valid overridable fields:")[-1]


def test_apply_pdk_overrides_type_mismatch_list_field(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="must be a list.*got str"):
        apply_pdk_overrides(base_pdk, {"dont_use": "ICG*"})


@pytest.mark.parametrize("field", ["lefs", "libs", "buffers", "fillers", "dont_use"])
def test_apply_pdk_overrides_rejects_non_string_list_element(
    tmp_path, minimal_ics55_pdk_factory, field
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(
        ValueError,
        match=f"PDK override '{field}' elements must be strings, got int at index 1",
    ):
        apply_pdk_overrides(base_pdk, {field: ["ok", 1]})


def test_apply_pdk_overrides_type_mismatch_float_field(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="must be a number.*got str"):
        apply_pdk_overrides(base_pdk, {"abc_load": "fast"})


def test_apply_pdk_overrides_type_mismatch_dict_field(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="must be a dict.*got list"):
        apply_pdk_overrides(base_pdk, {"latch_cells": ["ICG*"]})


def test_apply_pdk_overrides_name_rejected(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="'name'.*cannot be overridden"):
        apply_pdk_overrides(base_pdk, {"name": "custom"})


def test_apply_pdk_overrides_version_rejected(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="'version'.*cannot be overridden"):
        apply_pdk_overrides(base_pdk, {"version": "custom"})


def test_apply_pdk_overrides_root_rejected(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    base_pdk = get_pdk("ics55", pdk_root=pdk_root)

    with pytest.raises(ValueError, match="'root'.*cannot be overridden"):
        apply_pdk_overrides(base_pdk, {"root": "/other/pdk"})


def test_get_pdk_overrides_none_is_noop(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    pdk_default = get_pdk("ics55", pdk_root=pdk_root)
    pdk_with_none = get_pdk("ics55", pdk_root=pdk_root, overrides=None)

    assert pdk_with_none == pdk_default


def test_get_pdk_overrides_unknown_key_raises(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    with pytest.raises(ValueError, match="unknown PDK override fields"):
        get_pdk("ics55", pdk_root=pdk_root, overrides={"bogus": 1})


def test_get_pdk_overrides_applied_and_validated(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    pdk = get_pdk("ics55", pdk_root=pdk_root, overrides={"dont_use": ["DFFSRQX*"]})

    assert pdk.dont_use == ["DFFSRQX*"]

    with pytest.raises(ValueError, match="PDK tech LEF not found"):
        get_pdk("ics55", pdk_root=pdk_root, overrides={"tech": "/no/such.lef"})


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("mapping_file", "PDK mapping file not found"),
        ("sdc", "PDK SDC file not found"),
        ("spef", "PDK SPEF file not found"),
    ],
)
def test_get_pdk_optional_path_override_nonexistent_raises(
    tmp_path, minimal_ics55_pdk_factory, field, message
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    with pytest.raises(ValueError, match=message):
        get_pdk("ics55", pdk_root=pdk_root, overrides={field: "/no/such.file"})


@pytest.mark.parametrize("field", ["mapping_file", "sdc", "spef"])
def test_get_pdk_optional_path_override_existing_ok(tmp_path, minimal_ics55_pdk_factory, field):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    real_file = tmp_path / f"{field}.file"
    real_file.write_text("content\n")

    pdk = get_pdk("ics55", pdk_root=pdk_root, overrides={field: str(real_file)})

    assert getattr(pdk, field) == real_file


def test_get_pdk_gds_override_validated(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    with pytest.raises(ValueError, match="PDK GDS file not found"):
        get_pdk("ics55", pdk_root=pdk_root, overrides={"gds": ["/no/such.gds"]})

    real_gds = tmp_path / "cells.gds"
    real_gds.write_text("gds\n")
    pdk = get_pdk("ics55", pdk_root=pdk_root, overrides={"gds": [str(real_gds)]})
    assert pdk.gds == [real_gds]


def test_pdk_ics55_detects_versioned_gds_paths(tmp_path, minimal_ics55_pdk_factory):
    from chipcompiler.data.pdk import PDK_ICS55

    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rel_paths = [
        "IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/gds/ICsprout55_9TSVT_basic.gds",
        "IP/STD_cell/ICsprout55_SC9T_BASIC_LVT/gds/ICsprout55_9TLVT_basic.gds",
        "IP/STD_cell/ICsprout55_SC9T_BASIC_HVT/gds/ICsprout55_9THVT_basic.gds",
        "IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds",
        "IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds",
    ]
    expected = []
    for rel in rel_paths:
        path = (pdk_root / rel).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("gds\n", encoding="utf-8")
        expected.append(path)

    pdk = PDK_ICS55(pdk_root=pdk_root)

    assert pdk.version == "v2"
    assert pdk.gds == expected


def test_pdk_validate_optional_paths_absent_ok(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")

    pdk = get_pdk("ics55", pdk_root=pdk_root)

    assert pdk.mapping_file is None
    assert pdk.spef is None


def test_get_pdk_detects_layer_map_directly(tmp_path, minimal_ics55_pdk_factory):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    layer_map = pdk_root / "techfile" / "icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.write_text("MET1 drawing 11 0\n", encoding="utf-8")

    pdk = get_pdk("ics55", pdk_root=pdk_root)

    assert pdk.mapping_file == layer_map


def test_builtin_pdk_external_config_keeps_explicit_buffer_override(
    tmp_path, minimal_ics55_pdk_factory
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    pdk_config = tmp_path / "pdk.json"
    pdk_config.write_text(
        json.dumps(
            {
                "name": "ics55",
                "root": str(pdk_root),
                "buffers": ["CUSTOM_BUFFER"],
            }
        )
    )

    pdk = get_pdk("ics55", pdk_config=pdk_config)

    assert pdk.buffers == ["CUSTOM_BUFFER"]


def test_get_pdk_keeps_the_root_of_a_pdk_it_has_no_built_in_entry_for(tmp_path):
    """A custom PDK needs its root to find its own `ecc-configs/` overrides."""
    custom_root = tmp_path / "my-pdk"
    custom_root.mkdir()

    pdk = get_pdk("my-asic", pdk_root=custom_root, validate=False)

    assert pdk == PDK(name="my-asic", root=custom_root.resolve())


def test_get_pdk_leaves_the_root_unset_when_no_root_was_resolved(tmp_path):
    assert get_pdk("my-asic", validate=False).root is None


def test_pdk_ics55_defaults_to_v2_without_a_known_layout(tmp_path):
    assert get_pdk("ics55", pdk_root=tmp_path, validate=False).version == "v2"


@pytest.mark.parametrize(
    ("marker", "expected"), [(None, "v2"), ("ics55-v1", "v1"), ("ics55-v2", "v2")]
)
def test_pdk_ics55_version_marker_overrides_both_layouts(
    tmp_path, minimal_ics55_pdk_factory, marker, expected
):
    minimal_ics55_pdk_factory(tmp_path, release="v1")
    minimal_ics55_pdk_factory(tmp_path, release="v2")
    version = tmp_path / "VERSION"
    if marker is None:
        version.unlink()
    else:
        version.write_text(marker)

    assert get_pdk("ics55", pdk_root=tmp_path).version == expected


@pytest.mark.parametrize("release", ["v1", "v2"])
def test_complete_ics55_pdk_available_uses_selected_layout(
    tmp_path, minimal_ics55_pdk_factory, release
):
    from test.pdk_runtime import complete_ics55_pdk_available

    minimal_ics55_pdk_factory(tmp_path, release=release)
    if release == "v1":
        (tmp_path / "VERSION").write_text("ics55-v1")
    else:
        (tmp_path / "VERSION").unlink()
    assert complete_ics55_pdk_available(str(tmp_path))

    get_pdk("ics55", pdk_root=tmp_path).libs[-1].unlink()
    assert not complete_ics55_pdk_available(str(tmp_path))
