"""Upgrade safety for pin-based EMIR return maps in existing projects."""

from chipcompiler.params import parse_toml_params


def test_legacy_emir_pin_mapping_reports_net_migration_once():
    pins = {"VDD": "VSS", "VDDD": "VSSD"}
    params, errors = parse_toml_params({"emir": {"supply_ground_pins": pins}})
    assert params == {}
    assert len(errors) == 1
    assert "emir.supply_ground_pins" in errors[0]
    assert "emir.supply_ground_nets" in errors[0]
    assert "DEF" in errors[0]


def test_empty_legacy_emir_map_does_not_mask_net_pairs():
    nets = {"VDDIO": "VSSIO"}
    assert parse_toml_params({"emir": {"supply_ground_pins": {}, "supply_ground_nets": nets}}) == (
        {"emir.supply_ground_nets": nets},
        [],
    )
