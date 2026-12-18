from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import (
    EccData,
    EccStep,
    LogPaths,
    OriginDesign,
    SkippableStepEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule, DreamplaceRunMode
from chipcompiler.utility import json_write

from .test_module import FakeParams


@pytest.mark.parametrize(
    ("owner", "detailed_place_flag"),
    [
        (StepEnum.LEGALIZATION.value, 0),
        (SkippableStepEnum.TIMING_OPT.value, 0),
    ],
)
def test_legalization_params_follow_owner(tmp_path, owner, detailed_place_flag):
    config_path = tmp_path / "step" / "config" / "dreamplace_ecc.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    json_write(
        config_path,
        {
            "macro_only": 1,
            "cell_padding_sites": 3,
            "detailed_place_flag": 0,
            "post_legalization_adaptive_padding_flag": 1,
        },
    )
    workspace = Workspace(
        directory=Path(tmp_path / "workspace"),
        design=OriginDesign(name="gcd"),
        config={"dreamplace": config_path},
    )
    step = EccStep(
        directory=tmp_path / "step",
        name=owner,
        data=EccData(
            dir=tmp_path / "data",
            steps={owner: tmp_path / "data" / "pl"},
        ),
    )
    module: Any = DreamplaceModule(
        workspace=workspace,
        step=step,
        ecc_module=None,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
        output_def=tmp_path / "output.def",
        output_verilog=tmp_path / "output.v",
    )

    params = module._build_params(FakeParams, mode=DreamplaceRunMode.LEGALIZATION)

    assert {
        "macro_only": params.macro_only,
        "global_place_flag": params.global_place_flag,
        "legalize_flag": params.legalize_flag,
        "detailed_place_flag": params.detailed_place_flag,
        "cell_padding_sites": params.cell_padding_sites,
        "post_legalization_adaptive_padding_flag": params.post_legalization_adaptive_padding_flag,
    } == {
        "macro_only": 0,
        "global_place_flag": 0,
        "legalize_flag": 1,
        "detailed_place_flag": detailed_place_flag,
        "cell_padding_sites": 3,
        "post_legalization_adaptive_padding_flag": 0,
    }


@pytest.mark.parametrize(
    ("owner", "site_width"),
    [
        (StepEnum.LEGALIZATION.value, 200),
        (StepEnum.LEGALIZATION.value, 420),
        (SkippableStepEnum.TIMING_OPT.value, 200),
    ],
)
def test_geometry_legalization_preserves_configured_padding(
    tmp_path, monkeypatch, owner, site_width
):
    import dreamplace.Params as params_module
    import dreamplace.Placer as placer_module

    seen = []

    class FakeEngine:
        def __init__(self, params):
            self.params = params

        def setup_rawdb(self, **_kwargs):
            self.placedb = SimpleNamespace(pydb=SimpleNamespace(site_width=site_width))

        def write_back(self, path):
            Path(path).write_text("fixture")

        def write_verilog(self, path):
            Path(path).write_text("fixture")

        def run(self):
            seen.append((self.params.detailed_place_flag, self.params.cell_padding_sites))
            return {"hpwl": 1.0}

    module: Any = _module_for_owner(tmp_path, owner)
    vars(module)["ecc_module"] = SimpleNamespace(
        dir_workspace=str(tmp_path),
        verilog_save=lambda **kwargs: Path(kwargs["output_verilog"]).write_text("fixture"),
    )
    json_write(module.param_path, {"cell_padding_sites": 4, "detailed_place_flag": 1})
    monkeypatch.setattr(params_module, "Params", FakeParams)
    monkeypatch.setattr(placer_module, "PlacementEngine", FakeEngine)

    assert module.run_legalization() is True
    assert seen == [(0, 4)]


def _module_for_owner(tmp_path, step_name: str) -> DreamplaceModule:
    config_path = tmp_path / "step" / "config" / "dreamplace_ecc.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    json_write(config_path, {})
    workspace = Workspace(
        directory=Path(tmp_path / "workspace"),
        design=OriginDesign(name="gcd"),
        config={"dreamplace": config_path},
    )
    result_dir = tmp_path / "data" / "to"
    step = EccStep(
        directory=tmp_path / "step",
        name=step_name,
        data=EccData(dir=tmp_path / "data", steps={step_name: result_dir}),
        log=LogPaths(file=tmp_path / "step.log"),
    )
    return DreamplaceModule(
        workspace=workspace,
        step=step,
        ecc_module=None,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
        output_def=tmp_path / "output.def",
        output_verilog=tmp_path / "output.v",
    )


@pytest.mark.parametrize(
    ("mode", "step_name", "expected"),
    [
        (DreamplaceRunMode.PLACEMENT, StepEnum.PLACEMENT.value, 1),
        (DreamplaceRunMode.MACRO_PLACEMENT, StepEnum.MACRO_PLACEMENT.value, 0),
        (DreamplaceRunMode.LEGALIZATION, StepEnum.LEGALIZATION.value, 0),
        (DreamplaceRunMode.LEGALIZATION, SkippableStepEnum.TIMING_OPT.value, 0),
        (DreamplaceRunMode.TIMING_DRIVEN_DP, SkippableStepEnum.TIMING_OPT.value, 1),
    ],
)
def test_detailed_place_default_respects_run_mode(
    tmp_path, dreamplace_default_config, mode, step_name, expected
):
    module: Any = _module_for_owner(tmp_path, step_name)
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = resolve_flow_config(dreamplace_default_config, explicit_keys=())
    json_write(module.param_path, config)

    assert module._build_params(FakeParams, mode=mode).detailed_place_flag == expected


def test_placement_respects_explicit_detailed_place_disable(tmp_path, dreamplace_default_config):
    module: Any = _module_for_owner(tmp_path, StepEnum.PLACEMENT.value)
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = resolve_flow_config(dreamplace_default_config, explicit_keys=())
    config["detailed_place_flag"] = 0
    json_write(module.param_path, config)

    assert (
        module._build_params(FakeParams, mode=DreamplaceRunMode.PLACEMENT).detailed_place_flag == 0
    )


def test_run_legalization_allows_timing_opt_and_legalization_owners(tmp_path, monkeypatch):
    seen: list[str] = []

    def fake_run(self, *, mode: DreamplaceRunMode) -> bool:
        seen.append(self.step.name)
        assert mode is DreamplaceRunMode.LEGALIZATION
        return True

    monkeypatch.setattr(DreamplaceModule, "_run", fake_run)

    legalization = _module_for_owner(tmp_path, StepEnum.LEGALIZATION.value)
    timing_opt = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)
    placement = _module_for_owner(tmp_path, StepEnum.PLACEMENT.value)

    assert legalization.run_legalization() is True
    assert timing_opt.run_legalization() is True
    assert placement.run_legalization() is False
    assert seen == [StepEnum.LEGALIZATION.value, SkippableStepEnum.TIMING_OPT.value]


def test_timing_opt_legalize_log_does_not_reuse_step_log(tmp_path):
    legalization = _module_for_owner(tmp_path, StepEnum.LEGALIZATION.value)
    timing_opt = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)

    assert legalization._file_handler_path(mode=DreamplaceRunMode.LEGALIZATION) == str(
        tmp_path / "step.log"
    )
    assert timing_opt._file_handler_path(mode=DreamplaceRunMode.LEGALIZATION) == str(
        Path(timing_opt.result_dir) / "dreamplace_legalization.log"
    )


def test_macro_placement_log_does_not_reuse_step_log(tmp_path):
    macro_placement = _module_for_owner(tmp_path, StepEnum.MACRO_PLACEMENT.value)

    assert macro_placement._file_handler_path(mode=DreamplaceRunMode.MACRO_PLACEMENT) == str(
        Path(macro_placement.result_dir) / "dreamplace_macro_placement.log"
    )


def test_dreamplace_run_step_ignores_timing_opt(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner

    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(dreamplace_runner, "run_placement", lambda **kwargs: True)
    monkeypatch.setattr(dreamplace_runner, "run_legalization", lambda **kwargs: True)

    workspace = Workspace(directory=tmp_path / "workspace", design=OriginDesign(name="gcd"))
    step = EccStep(name=SkippableStepEnum.TIMING_OPT.value)

    assert dreamplace_runner.run_step(workspace, step) is False


def test_legalize_layout_rebuilds_from_sources_and_closes_on_failure(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner
    from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule

    module: Any = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)
    staging_def = tmp_path / "sizer.def.gz"
    staging_verilog = tmp_path / "sizer.v.gz"
    created = []
    closed = []

    class LocalEcc:
        def close(self):
            closed.append(True)

    def fake_create_db_engine(workspace, load_step):
        created.append(
            (
                load_step.input.def_,
                load_step.input.verilog,
                load_step.input.db,
                load_step.name,
                workspace,
            )
        )
        return LocalEcc()

    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(dreamplace_runner.ecc_runner, "create_db_engine", fake_create_db_engine)
    monkeypatch.setattr(DreamplaceModule, "run_legalization", lambda self: False)

    assert (
        dreamplace_runner.legalize_layout(
            module.workspace,
            module.step,
            staging_def,
            staging_verilog,
        )
        is None
    )
    assert created == [
        (staging_def, staging_verilog, None, SkippableStepEnum.TIMING_OPT.value, module.workspace)
    ]
    assert closed == [True]


def test_legalize_layout_returns_none_without_dreamplace_config(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner

    workspace = Workspace(directory=tmp_path / "workspace", design=OriginDesign(name="gcd"))
    step = EccStep(name=SkippableStepEnum.TIMING_OPT.value)
    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)

    assert (
        dreamplace_runner.legalize_layout(
            workspace,
            step,
            tmp_path / "sizer.def.gz",
            tmp_path / "sizer.v.gz",
        )
        is None
    )


def test_legalize_layout_fills_missing_dreamplace_config_without_clobbering(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner
    from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule

    workspace_dir = tmp_path / "workspace"
    config_path = workspace_dir / "config" / "dreamplace_ecc.json"
    config_path.parent.mkdir(parents=True)
    json_write(config_path, {})
    workspace = Workspace(
        directory=Path(workspace_dir),
        design=OriginDesign(name="gcd"),
        config={"db": workspace_dir / "config" / "db_ecc.json"},
    )
    step = EccStep(
        directory=tmp_path / "step",
        name=SkippableStepEnum.TIMING_OPT.value,
        data=EccData(
            dir=tmp_path / "data",
            steps={SkippableStepEnum.TIMING_OPT.value: tmp_path / "data" / "to"},
        ),
        log=LogPaths(file=tmp_path / "step.log"),
    )
    engine = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "create_db_engine",
        lambda *args, **kwargs: engine,
    )
    monkeypatch.setattr(DreamplaceModule, "run_legalization", lambda self: True)

    assert (
        dreamplace_runner.legalize_layout(
            workspace,
            step,
            tmp_path / "sizer.def.gz",
            tmp_path / "sizer.v.gz",
        )
        is engine
    )
    assert workspace.config["db"] == workspace_dir / "config" / "db_ecc.json"
    assert workspace.config["dreamplace"] == config_path


def test_legalize_layout_returns_engine_when_legalize_succeeds(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner
    from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule

    module: Any = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)
    engine = SimpleNamespace(close=lambda: (_ for _ in ()).throw(AssertionError("closed")))

    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "create_db_engine",
        lambda *args, **kwargs: engine,
    )
    monkeypatch.setattr(DreamplaceModule, "run_legalization", lambda self: True)

    assert (
        dreamplace_runner.legalize_layout(
            module.workspace,
            module.step,
            tmp_path / "sizer.def.gz",
            tmp_path / "sizer.v.gz",
        )
        is engine
    )


def test_timing_driven_dp_params_and_log_isolation(tmp_path):
    timing_opt = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)
    json_write(
        timing_opt.param_path,
        {
            "cell_padding_sites": 0,
            "detailed_place_flag": 0,
            "with_sta": 0,
            "timing_rc_mode": "placement",
            "spef_input": "stale.spef",
        },
    )

    params = timing_opt._build_params(FakeParams, mode=DreamplaceRunMode.TIMING_DRIVEN_DP)

    assert {
        "global_place_flag": params.global_place_flag,
        "legalize_flag": params.legalize_flag,
        "skip_legalize_if_legal_flag": params.skip_legalize_if_legal_flag,
        "detailed_place_flag": params.detailed_place_flag,
        "detailed_place_iters": params.detailed_place_iters,
        "detailed_place_with_padding_flag": params.detailed_place_with_padding_flag,
        "cell_padding_sites": params.cell_padding_sites,
        "single_side_cell_padding_flag": params.single_side_cell_padding_flag,
        "detailed_place_timing_weight_flag": params.detailed_place_timing_weight_flag,
        "detailed_place_net_weight_max": params.detailed_place_net_weight_max,
        "detailed_place_critical_max_disp_rows": params.detailed_place_critical_max_disp_rows,
        "detailed_place_sequential_max_disp_rows": params.detailed_place_sequential_max_disp_rows,
        "detailed_place_lock_clock_tree_flag": params.detailed_place_lock_clock_tree_flag,
        "zero_clock_net_weight_flag": params.zero_clock_net_weight_flag,
        "with_sta": params.with_sta,
        "place_io_engine": params.place_io_engine,
        "spef": params.design_inputs["spef"],
        "rcx_config": params.design_inputs["rcx_config"],
    } == {
        "global_place_flag": 0,
        "legalize_flag": 1,
        "skip_legalize_if_legal_flag": 1,
        "detailed_place_flag": 1,
        "detailed_place_iters": 2,
        "detailed_place_with_padding_flag": 1,
        "cell_padding_sites": 1,
        "single_side_cell_padding_flag": 1,
        "detailed_place_timing_weight_flag": 1,
        "detailed_place_net_weight_max": 4.0,
        "detailed_place_critical_max_disp_rows": -1.0,
        "detailed_place_sequential_max_disp_rows": 14.0,
        "detailed_place_lock_clock_tree_flag": 1,
        "zero_clock_net_weight_flag": 1,
        "with_sta": 1,
        "place_io_engine": "eccdb",
        "spef": "",
        "rcx_config": "",
    }
    assert timing_opt._file_handler_path(mode=DreamplaceRunMode.TIMING_DRIVEN_DP) == str(
        Path(timing_opt.result_dir) / "dreamplace_timing_dp.log"
    )


def test_refine_layout_timing_dp_writes_output_and_closes_engine(tmp_path, monkeypatch):
    import dreamplace.Params as params_module
    import dreamplace.Placer as placer_module

    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner

    module: Any = _module_for_owner(tmp_path, SkippableStepEnum.TIMING_OPT.value)
    closed = []
    engine = SimpleNamespace(close=lambda: closed.append(True))
    out_def = tmp_path / "sizer_setup.def.gz"
    out_def.write_text("stale")

    class FakeEngine:
        def __init__(self, params):
            assert params.place_io_engine == "eccdb"

        def setup_rawdb(self, *, data_manager):
            assert data_manager is engine

        def run(self):
            return {"status": "ok"}

        def write_back(self, path):
            assert Path(path) == out_def
            assert not out_def.exists()
            out_def.write_text("tdp def\n", encoding="utf-8")

    monkeypatch.setattr(params_module, "Params", FakeParams)
    monkeypatch.setattr(placer_module, "PlacementEngine", FakeEngine)
    monkeypatch.setattr(dreamplace_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(
        dreamplace_runner.ecc_runner,
        "create_db_engine",
        lambda *args, **kwargs: engine,
    )

    assert (
        dreamplace_runner.refine_layout_timing_dp(
            module.workspace,
            module.step,
            tmp_path / "sizer.def.gz",
            tmp_path / "sizer.v.gz",
            output_def=out_def,
        )
        is True
    )
    assert out_def.read_text(encoding="utf-8") == "tdp def\n"
    assert closed == [True]


@pytest.mark.parametrize("mode", list(DreamplaceRunMode))
def test_real_params_resolve_eccdb_modes(tmp_path, mode, dreamplace_default_config):
    params = pytest.importorskip("dreamplace.Params").Params
    module = _module_for_owner(tmp_path, mode.value)
    config = dict(dreamplace_default_config)
    if mode is DreamplaceRunMode.PLACEMENT:
        from chipcompiler.tools.ecc_dreamplace.builder import resolve_placement_parameters

        config = resolve_placement_parameters(config, {}, None)
    if mode is DreamplaceRunMode.DIFF_OPT:
        config["buffering_candidate_drive_strength_table"] = str(tmp_path / "drive.json")
    json_write(module.param_path, config)
    actual = module._build_params(params, mode=mode)
    assert actual.place_io_engine == "eccdb"
    if mode is DreamplaceRunMode.PLACEMENT:
        assert not actual.fast_egr_l_shape_flag
        assert not actual.fast_egr_area_adjust_flag
