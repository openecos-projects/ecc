"""Unit tests for post-harden LATEST_PNR wave grouping, GDS/DEF handoff, and PDK signoff schema."""

import json
from pathlib import Path

import pytest

from chipcompiler.data import (
    DEFAULT_SKIP_STEPS,
    EccOutput,
    EccStep,
    FlowStepCategory,
    OriginDesign,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    ToolName,
    Workspace,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.plan import flow_target, plan_flow, preset_chain
from chipcompiler.data.flow.policy import FlowInputResolver, analysis_wave_end
from chipcompiler.data.flow.stages import plan_stages
from chipcompiler.data.handshake.files import (
    load_request,
    load_response,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.messages import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
)
from chipcompiler.data.pdk import (
    PDK_CONTENT_PATH_FIELDS,
    PDK_ICS55,
    apply_pdk_overrides,
)
from chipcompiler.data.workspace import Flow
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.step.chain import build_workspace_step_for_info, resolve_step_inputs

_POST_HARDEN_CHECKERS = (
    SkippableStepEnum.GDS_DRC.value,
    SkippableStepEnum.DENSITY_CHECK.value,
    SkippableStepEnum.GDS_ANTENNA.value,
    SkippableStepEnum.GDS_LVS.value,
)


def _ledger_records(*, include_chip_finish: bool, include_dummy_fill: bool) -> list[dict]:
    records = [
        {
            "name": StepEnum.FILLER.value,
            "tool": ToolName.ECC.value,
            "category": FlowStepCategory.PNR.value,
            "state": StateEnum.Success.value,
            "directory": "13_filler_ecc",
        },
        {
            "name": StepEnum.HARDEN.value,
            "tool": ToolName.ECC.value,
            "category": FlowStepCategory.PNR.value,
            "state": StateEnum.Success.value,
            "directory": "22_harden_ecc",
        },
    ]
    if include_chip_finish:
        records.append(
            {
                "name": SkippableStepEnum.CHIP_FINISH.value,
                "tool": ToolName.KLAYOUT.value,
                "category": FlowStepCategory.PNR.value,
                "state": StateEnum.Unstart.value,
                "directory": "23_chip_finish_klayout",
            }
        )
    if include_dummy_fill:
        records.append(
            {
                "name": SkippableStepEnum.DUMMY_FILL.value,
                "tool": ToolName.KLAYOUT.value,
                "category": FlowStepCategory.PNR.value,
                "state": StateEnum.Unstart.value,
                "directory": "24_dummy_fill_klayout",
            }
        )
    for offset, name in enumerate(_POST_HARDEN_CHECKERS, start=25):
        records.append(
            {
                "name": name,
                "tool": ToolName.KLAYOUT.value,
                "category": FlowStepCategory.CHECKER.value,
                "state": StateEnum.Unstart.value,
                "directory": f"{offset}_{name}_klayout",
            }
        )
    return records


@pytest.mark.parametrize(
    ("include_chip_finish", "include_dummy_fill", "expected_source"),
    [
        (False, False, StepEnum.HARDEN.value),
        (True, False, SkippableStepEnum.CHIP_FINISH.value),
        (False, True, SkippableStepEnum.DUMMY_FILL.value),
        (True, True, SkippableStepEnum.DUMMY_FILL.value),
    ],
)
def test_latest_pnr_chaining_and_parallel_wave_grouping(
    include_chip_finish, include_dummy_fill, expected_source
):
    records = _ledger_records(
        include_chip_finish=include_chip_finish,
        include_dummy_fill=include_dummy_fill,
    )
    resolver = FlowInputResolver(records)
    first_checker = next(
        idx for idx, rec in enumerate(records) if rec["name"] == SkippableStepEnum.GDS_DRC.value
    )

    for idx in range(first_checker, len(records)):
        assert resolver.input_step_name(idx) == expected_source

    # All 4 post-harden checkers group into a single parallel analysis wave.
    assert analysis_wave_end(records, first_checker) == len(records)


def test_rtl2gds_flow_target_stays_harden_and_stages_group_post_harden_checkers():
    chain = preset_chain("rtl2gds")
    assert flow_target(chain) == StepEnum.HARDEN.value

    default_plan = plan_flow(chain, skip_steps=DEFAULT_SKIP_STEPS)
    assert len(default_plan.enabled_steps) == 21
    assert default_plan.errors == ()

    full_plan = plan_flow(chain, skip_steps=(SkippableStepEnum.DIFF_OPT.value,))
    stages = {
        step.name: stage
        for step, stage in zip(full_plan.steps, plan_stages(full_plan.steps), strict=True)
    }
    checker_stages = {stages[name].stage for name in _POST_HARDEN_CHECKERS}
    assert len(checker_stages) == 1
    assert stages[SkippableStepEnum.GDS_DRC.value].parallel_with == (
        SkippableStepEnum.DENSITY_CHECK.value,
        SkippableStepEnum.GDS_ANTENNA.value,
        SkippableStepEnum.GDS_LVS.value,
    )


def _flow_entry(
    name: str, tool: str, directory: str, category: FlowStepCategory = FlowStepCategory.PNR
) -> FlowStepEntry:
    return {
        "name": name,
        "tool": tool,
        "category": category.value,
        "state": StateEnum.Unstart.value,
        "directory": directory,
    }


def test_gds_and_def_verilog_preserved_across_harden_chip_finish_and_dummy_fill(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    filler_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(StepEnum.FILLER.value, ToolName.ECC.value, "13_filler_ecc"),
        None,
    )
    harden_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(StepEnum.HARDEN.value, ToolName.ECC.value, "22_harden_ecc"),
        filler_step,
    )
    chip_finish_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(
            SkippableStepEnum.CHIP_FINISH.value, ToolName.KLAYOUT.value, "23_chip_finish_klayout"
        ),
        harden_step,
    )
    dummy_fill_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(
            SkippableStepEnum.DUMMY_FILL.value, ToolName.KLAYOUT.value, "24_dummy_fill_klayout"
        ),
        chip_finish_step,
    )
    lvs_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(
            SkippableStepEnum.GDS_LVS.value,
            ToolName.KLAYOUT.value,
            "28_gds_lvs_klayout",
            FlowStepCategory.CHECKER,
        ),
        dummy_fill_step,
    )
    assert filler_step is not None
    assert harden_step is not None
    assert chip_finish_step is not None
    assert dummy_fill_step is not None
    assert lvs_step is not None

    assert chip_finish_step.input.gds == harden_step.output.gds
    assert chip_finish_step.input.def_ == filler_step.output.def_
    assert chip_finish_step.input.verilog == filler_step.output.verilog

    assert dummy_fill_step.input.gds == chip_finish_step.output.gds
    assert dummy_fill_step.input.def_ == filler_step.output.def_
    assert dummy_fill_step.input.verilog == filler_step.output.verilog

    assert lvs_step.input.gds == dummy_fill_step.output.gds
    assert lvs_step.input.def_ == filler_step.output.def_
    assert lvs_step.input.verilog == filler_step.output.verilog

    # Sanity check resolve_step_inputs directly as well.
    resolved_def, resolved_v, _db, resolved_gds = resolve_step_inputs(workspace, dummy_fill_step)
    assert resolved_def == filler_step.output.def_
    assert resolved_v == filler_step.output.verilog
    assert resolved_gds == dummy_fill_step.output.gds


def test_handshake_roundtrips_design_gds(tmp_path):
    step_dir = tmp_path / "25_gds_drc_klayout"
    gds_path = tmp_path / "22_harden_ecc" / "output" / "gcd_harden.gds"
    req = StepRequest(
        workspace_directory=tmp_path,
        step=SkippableStepEnum.GDS_DRC.value,
        tool=ToolName.KLAYOUT.value,
        step_directory=step_dir.name,
        attempt_id="a1",
        inputs=StepInputs(design=DesignFiles(gds=gds_path)),
        design_source=None,
        upstream={},
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    loaded_req = load_request(step_dir)
    assert loaded_req.inputs.design.gds == gds_path

    rsp = StepResponse(
        step=SkippableStepEnum.DUMMY_FILL.value,
        tool=ToolName.KLAYOUT.value,
        attempt_id="a1",
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(gds=gds_path),
        design_states=frozenset(),
        outputs={},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )
    write_response(step_dir, rsp)
    loaded_rsp = load_response(step_dir)
    assert loaded_rsp is not None
    assert loaded_rsp.design.gds == gds_path


def test_check_step_result_for_gds_only_and_report_only_steps(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"), flow=Flow(data={}))
    engine = EngineFlow(workspace)

    fill_dir = tmp_path / "24_dummy_fill_klayout"
    fill_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(SkippableStepEnum.DUMMY_FILL.value, ToolName.KLAYOUT.value, fill_dir.name),
        None,
    )
    assert fill_step is not None
    assert engine.check_step_result(fill_step) is False

    fill_step.output.gds.parent.mkdir(parents=True, exist_ok=True)
    fill_step.output.gds.write_bytes(b"gds-bytes")
    assert engine.check_step_result(fill_step) is False

    fill_step.feature.step.parent.mkdir(parents=True, exist_ok=True)
    fill_step.feature.step.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    assert engine.check_step_result(fill_step) is True

    drc_dir = tmp_path / "25_gds_drc_klayout"
    drc_step = build_workspace_step_for_info(
        workspace,
        _flow_entry(
            SkippableStepEnum.GDS_DRC.value,
            ToolName.KLAYOUT.value,
            drc_dir.name,
            FlowStepCategory.CHECKER,
        ),
        fill_step,
    )
    assert drc_step is not None
    assert engine.check_step_result(drc_step) is False
    drc_step.feature.step.parent.mkdir(parents=True, exist_ok=True)
    drc_step.feature.step.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    assert engine.check_step_result(drc_step) is True

    # KLayout steps never initialize native iDB.
    assert engine.init_db_engine_for_step(drc_step) is True


def test_engine_flow_skips_uninstalled_klayout_step_cleanly(tmp_path):
    step_entry = _flow_entry(
        SkippableStepEnum.CHIP_FINISH.value,
        ToolName.KLAYOUT.value,
        "23_chip_finish_klayout",
    )
    home = tmp_path / "home"
    home.mkdir(parents=True)
    flow_path = home / "flow.json"
    flow_path.write_text(json.dumps({"schema_version": 3, "steps": [step_entry]}), encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        flow=Flow(path=flow_path),
    )
    engine = EngineFlow(workspace)
    step = build_workspace_step_for_info(workspace, step_entry, None)
    assert step is not None

    state = engine.run_step(step)
    assert state == StateEnum.Skipped
    persisted = engine.get_step(SkippableStepEnum.CHIP_FINISH.value, ToolName.KLAYOUT.value)
    assert persisted is not None
    assert persisted["state"] == StateEnum.Skipped.value


def test_legacy_skip_steps_keeps_post_harden_klayout_steps_opt_in():
    from chipcompiler.data.flow.build import build_dynamic_flow_data
    from chipcompiler.rtl2gds import POST_HARDEN_KLAYOUT_STEPS, effective_post_harden_skips

    legacy = {"preset": "rtl2gds", "skip_steps": ["diff_opt"]}
    effective = effective_post_harden_skips(legacy, ("diff_opt",))
    assert set(effective) >= POST_HARDEN_KLAYOUT_STEPS

    ledger = build_dynamic_flow_data(legacy)
    step_names = [step["name"] for step in ledger.get("steps", [])]
    assert step_names[-1] == StepEnum.HARDEN.value
    assert POST_HARDEN_KLAYOUT_STEPS.isdisjoint(step_names)

    opted_in = {
        "preset": "rtl2gds",
        "skip_steps": [
            "diff_opt",
            "chip_finish",
            "dummy_fill",
            "density_check",
            "gds_antenna",
            "gds_lvs",
        ],
    }
    opted_ledger = build_dynamic_flow_data(opted_in)
    opted_names = [step["name"] for step in opted_ledger.get("steps", [])]
    assert SkippableStepEnum.GDS_DRC.value in opted_names


def test_pdk_signoff_schema_auto_populates_and_supports_overrides(tmp_path):
    pdk_root = tmp_path / "ics55"
    (pdk_root / "VERSION").parent.mkdir(parents=True)
    (pdk_root / "VERSION").write_text("ics55-v2\n", encoding="utf-8")

    # Without signoff files on disk, ICS55 v2 still instantiates cleanly with None/empty defaults.
    pdk_empty = PDK_ICS55(pdk_root=pdk_root)
    assert pdk_empty.klayout_drc_deck is None
    assert pdk_empty.cdl == []

    # Populate signoff assets and verify automatic discovery.
    assets = [
        "pv/klayout/drc/ics55.drc",
        "pv/klayout/drc/ics55_density.drc",
        "pv/klayout/drc/ics55_ant.drc",
        "pv/klayout/lvs/ics55.lvs",
        "pv/klayout/scripts/filler.rb",
        "pv/klayout/scripts/sealring.py",
        "IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/cdl/ICsprout55_9TSVT_basic.cdl",
        "IP/IO/lef/ics55_bondpad.lef",
        "IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds",
    ]
    for rel in assets:
        target = pdk_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# asset\n", encoding="utf-8")

    pdk = PDK_ICS55(pdk_root=pdk_root)
    assert pdk.klayout_drc_deck == pdk_root / "pv/klayout/drc/ics55.drc"
    assert pdk.klayout_density_deck == pdk_root / "pv/klayout/drc/ics55_density.drc"
    assert pdk.klayout_antenna_deck == pdk_root / "pv/klayout/drc/ics55_ant.drc"
    assert pdk.klayout_lvs_deck == pdk_root / "pv/klayout/lvs/ics55.lvs"
    assert pdk.klayout_filler_script == pdk_root / "pv/klayout/scripts/filler.rb"
    assert pdk.klayout_sealring_script == pdk_root / "pv/klayout/scripts/sealring.py"
    assert pdk.cdl == [
        pdk_root / "IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/cdl/ICsprout55_9TSVT_basic.cdl"
    ]
    assert pdk.bondpad_lef == pdk_root / "IP/IO/lef/ics55_bondpad.lef"
    assert pdk.bondpad_gds == pdk_root / "IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds"

    assert {
        "klayout_drc_deck",
        "klayout_density_deck",
        "klayout_antenna_deck",
        "klayout_lvs_deck",
        "klayout_filler_script",
        "klayout_sealring_script",
        "cdl",
        "bondpad_lef",
        "bondpad_gds",
    } <= PDK_CONTENT_PATH_FIELDS

    custom_drc = tmp_path / "custom.drc"
    overridden = apply_pdk_overrides(pdk, {"klayout_drc_deck": str(custom_drc)})
    assert overridden.klayout_drc_deck == Path(custom_drc)
    assert isinstance(EccOutput(), EccOutput)
    assert isinstance(EccStep(), EccStep)
