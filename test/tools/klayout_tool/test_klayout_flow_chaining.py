"""Unit tests for post-harden LATEST_PNR wave grouping, GDS/DEF handoff, and PDK signoff schema."""

import json
from pathlib import Path

import pytest

from chipcompiler.data import (
    POST_HARDEN_STEPS,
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
from chipcompiler.engine.step.chain import build_workspace_step_for_info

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
    from chipcompiler.rtl2gds import resolve_skip_steps

    default_plan = plan_flow(preset_chain("rtl2gds"), skip_steps=resolve_skip_steps(None))
    assert len(default_plan.enabled_steps) == 21
    assert default_plan.errors == ()

    chain = preset_chain("rtl2gds", klayout_signoff=True)
    assert flow_target(chain) == StepEnum.HARDEN.value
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

    # Only the post-harden steps take a GDS from the chain.
    assert harden_step.input.gds is None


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
    assert fill_step.output.db == ""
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
    assert drc_step.output.db == ""
    assert engine.check_step_result(drc_step) is False
    drc_step.feature.step.parent.mkdir(parents=True, exist_ok=True)
    drc_step.feature.step.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    assert engine.check_step_result(drc_step) is True

    # KLayout steps never initialize native iDB.
    assert engine.init_db_engine_for_step(drc_step) is True


def test_a_klayout_step_without_its_handler_fails_with_the_reason(tmp_path, monkeypatch):
    from chipcompiler.tools.klayout_tool import runner as klayout_runner

    step_entry = _flow_entry(
        SkippableStepEnum.CHIP_FINISH.value,
        ToolName.KLAYOUT.value,
        "23_chip_finish_klayout",
    )
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = build_workspace_step_for_info(workspace, step_entry, None)
    assert step is not None
    missing = "chipcompiler.tools.klayout_tool.not_landed"
    monkeypatch.setitem(
        klayout_runner._STEP_HANDLERS, SkippableStepEnum.CHIP_FINISH.value, (missing, "run")
    )

    with pytest.raises(RuntimeError, match=f"'chip_finish' has no handler: {missing}"):
        klayout_runner.run_step(workspace, step)


_AFTER_HARDEN_ALL = list(POST_HARDEN_STEPS)


@pytest.mark.parametrize(
    ("flow_config", "after_harden"),
    [
        pytest.param({"preset": "rtl2gds"}, [], id="flag-absent"),
        pytest.param({"preset": "rtl2gds", "skip_steps": []}, [], id="flag-absent-nothing-skipped"),
        pytest.param(
            {"preset": "rtl2gds", "klayout_signoff": False, "skip_steps": []}, [], id="flag-off"
        ),
        pytest.param(
            {"preset": "rtl2gds", "klayout_signoff": True}, _AFTER_HARDEN_ALL, id="flag-on"
        ),
        pytest.param(
            {"preset": "rtl2gds", "klayout_signoff": True, "skip_steps": ["gds_lvs"]},
            [name for name in _AFTER_HARDEN_ALL if name != "gds_lvs"],
            id="flag-on-skip-one",
        ),
    ],
)
def test_klayout_signoff_decides_the_post_harden_steps_a_run_builds(flow_config, after_harden):
    from chipcompiler.data.flow.build import build_dynamic_flow_data

    names = [step["name"] for step in build_dynamic_flow_data(flow_config).get("steps", [])]
    assert names[names.index(StepEnum.HARDEN.value) + 1 :] == after_harden


@pytest.mark.parametrize("klayout_signoff", [False, True])
def test_every_creation_path_follows_klayout_signoff(klayout_signoff):
    from chipcompiler.data.flow.build import build_dynamic_flow_data
    from chipcompiler.data.workspace.config import flow_range_for_preset
    from chipcompiler.rtl2gds import build_flow_range

    config = {"preset": "rtl2gds", "klayout_signoff": klayout_signoff}
    last = StepEnum.HARDEN.value if not klayout_signoff else SkippableStepEnum.GDS_LVS.value
    ledger = [step["name"] for step in build_dynamic_flow_data(config).get("steps", [])]
    planned = [name for name, _tool in preset_chain("rtl2gds", klayout_signoff=klayout_signoff)]
    ranged = [
        str(step)
        for step, _tool, _state in build_flow_range(
            "synthesis", last, skip=("diff_opt",), klayout_signoff=klayout_signoff
        )
    ]

    assert flow_range_for_preset("rtl2gds", klayout_signoff=klayout_signoff) == ("synthesis", last)
    assert ledger[-1] == planned[-1] == ranged[-1] == last
    assert ledger == ranged == [name for name in planned if name != "diff_opt"]

    # A rerun (`ecc run --from`) reconciles against the same chain.
    from chipcompiler.engine.reconcile import _target_entries

    reconciled = [name for name, _tool in _target_entries({**config, "skip_steps": ["diff_opt"]})]
    assert reconciled == ledger


@pytest.mark.parametrize("flag", ["true", 1, None])
def test_klayout_signoff_must_be_a_boolean(flag):
    from chipcompiler.rtl2gds import resolve_klayout_signoff

    with pytest.raises(ValueError, match="klayout_signoff must be a boolean"):
        resolve_klayout_signoff({"klayout_signoff": flag})

    # A rerun reconciles through the same resolver, so it rejects the flag too.
    from chipcompiler.engine.reconcile import _target_entries

    with pytest.raises(ValueError, match="klayout_signoff must be a boolean"):
        _target_entries({"start": "synthesis", "end": "harden", "klayout_signoff": flag})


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


@pytest.mark.parametrize("klayout_signoff", [False, True])
def test_run_preflight_probes_the_klayout_cli_only_with_klayout_signoff(klayout_signoff):
    from chipcompiler.cli.inspection import env_probe

    components = env_probe.probe_components_for_preset("rtl2gds", klayout_signoff=klayout_signoff)

    assert ("klayout-cli" in components) is klayout_signoff


def test_a_missing_klayout_cli_fails_its_probe(monkeypatch):
    from chipcompiler.cli.inspection import env_probe

    monkeypatch.setenv("KLAYOUT_BIN", "/nonexistent/klayout")
    [result] = env_probe.probe_environment(("klayout-cli",))

    assert result.status == env_probe.FAIL
    assert "KLAYOUT_BIN" in result.remediation


@pytest.mark.parametrize("klayout_signoff", [None, False, True])
def test_param_commands_see_the_klayout_steps_only_with_klayout_signoff(tmp_path, klayout_signoff):
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.cli.project.flow_selection import project_preset_step_names

    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "gcd.v").write_text("module gcd(input clk); endmodule\n")
    (tmp_path / "pdk").mkdir()
    (tmp_path / "pdk" / "VERSION").write_text("ics55-v2\n")
    flag = "" if klayout_signoff is None else f"klayout_signoff = {str(klayout_signoff).lower()}\n"
    config_path = tmp_path / "ecc.toml"
    config_path.write_text(
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = ["rtl/gcd.v"]\nclock_port = "clk"\n'
        f'frequency_mhz = 100.0\n\n[pdk]\nname = "ics55"\nroot = "{tmp_path / "pdk"}"\n\n'
        f'[flow]\npreset = "rtl2gds"\n{flag}'
    )

    # `ecc param set/list/edit` ask this which steps the flow has, so a
    # KLayout step option is accepted exactly when the project opts in.
    names = project_preset_step_names(load_project_config(str(config_path)))
    assert names is not None
    present = [step for step in POST_HARDEN_STEPS if step in names]
    assert present == (list(POST_HARDEN_STEPS) if klayout_signoff else [])
