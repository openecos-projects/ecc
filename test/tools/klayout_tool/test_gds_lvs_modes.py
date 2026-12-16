"""gds_lvs modes: transistor-level LVS and black-box (abstract) LVS."""

import json
from pathlib import Path

import pytest

from chipcompiler.data import PDK, OriginDesign, SkippableStepEnum, Workspace
from chipcompiler.params import list_schemas
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool.builder import build_step, build_step_space
from chipcompiler.tools.klayout_tool.lvs import run_gds_lvs
from chipcompiler.tools.klayout_tool.runner import run_step
from test.tools.klayout_tool.lvs_support import (
    ICS55_LVS_DECK,
    ICS55_SVT_CDL,
    LIVE_LVS_AVAILABLE,
    MINI_BLOCK_DEF,
    build_mini_inv_gds,
    fake_klayout,
    lvs_setup,
)


def test_mode_is_a_registered_choice_defaulting_to_transistor():
    schema = next(schema for schema in list_schemas() if schema.param == "gds_lvs.mode")
    assert schema.default == "transistor"
    assert schema.choices == ("transistor", "blackbox")


@pytest.mark.parametrize(
    ("mode", "blackbox_cells"),
    [("transistor", None), ("blackbox", "FILLCAP4_9TSVT,INVX1_9TSVT")],
)
def test_blackbox_mode_passes_the_library_cells_the_schematic_uses(
    tmp_path, monkeypatch, mode, blackbox_cells
):
    workspace, step = lvs_setup(tmp_path)
    workspace.parameters.data["gds_lvs"] = {"mode": mode}
    calls = fake_klayout(monkeypatch, returncode=1)
    with pytest.raises(RuntimeError):
        run_gds_lvs(workspace, step)
    # The device-free tap is not a schematic instance, so it is never black-boxed.
    assert calls[0].get("blackbox_cells") == blackbox_cells


@pytest.mark.parametrize("mode", ["abstract", "", True])
def test_an_unknown_mode_raises(tmp_path, monkeypatch, mode):
    workspace, step = lvs_setup(tmp_path)
    workspace.parameters.data["gds_lvs"] = {"mode": mode}
    calls = fake_klayout(monkeypatch)
    with pytest.raises(ValueError, match="option mode must be one of transistor, blackbox"):
        run_gds_lvs(workspace, step)
    assert calls == []


def _run_live(tmp_path: Path, name: str, mode: str, *, inject_short: bool) -> dict:
    in_def = tmp_path / f"{name}.def"
    in_def.write_text(MINI_BLOCK_DEF, encoding="utf-8")
    gds = tmp_path / f"{name}.gds"
    build_mini_inv_gds(gds, inject_short=inject_short)
    workspace = Workspace(
        directory=tmp_path / name,
        design=OriginDesign(name="mini_inv"),
        pdk=PDK(name="ics55-v2", klayout_lvs_deck=ICS55_LVS_DECK, cdl=[ICS55_SVT_CDL]),
    )
    workspace.parameters.data["gds_lvs"] = {"mode": mode}
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.GDS_LVS.value,
        input_def=in_def,
        input_verilog=None,
        input_gds=gds,
    )
    build_step_space(step)
    assert run_step(workspace, step) is True
    assert step.feature.step is not None
    summary = json.loads(Path(step.feature.step).read_text(encoding="utf-8"))
    gate = next(
        item
        for item in post_harden_step_checklist_items(workspace, step)
        if item["id"] == "qor.gds_lvs.clean"
    )
    return {**summary, "gate": gate["state"]}


@pytest.mark.skipif(
    not LIVE_LVS_AVAILABLE,
    reason="Requires live KLayout binary (KLAYOUT_BIN) and ICS55 assets under ECC_PDK_ROOT",
)
def test_live_blackbox_lvs_checks_the_wiring_between_cells(tmp_path):
    clean = _run_live(tmp_path, "clean", "blackbox", inject_short=False)
    assert clean["mode"] == "blackbox"
    assert clean["blackbox_cells"] == ["FILLCAP4_9TSVT", "INVX1_9TSVT"]
    assert (clean["status"], clean["matched"], clean["gate"]) == ("Match", True, "pass")
    # Black-boxed cells hold no devices; their instances are what is compared.
    assert clean["layout_devices"] == 0
    assert clean["layout_subcircuits"] >= 2

    # A short between the inverter's input and output nets is wiring, so the
    # black-box run still catches it.
    shorted = _run_live(tmp_path, "shorted", "blackbox", inject_short=True)
    assert (shorted["matched"], shorted["gate"]) == (False, "failed")
