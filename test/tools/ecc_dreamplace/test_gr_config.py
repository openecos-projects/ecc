"""Public parameter handoff and geometry isolation for GR timing."""

import json

import pytest

from chipcompiler.data import EccData, EccStep, OriginDesign, StepEnum, Workspace
from chipcompiler.data.step_parameters import step_parameter_view
from chipcompiler.data.workspace.config_overrides import apply_config_overrides
from chipcompiler.params import build_step_params, parse_toml_params, resolve_parameters
from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule, DreamplaceRunMode

from .test_module import FakeParams


def test_gr_public_handoff_and_geometry_isolation(tmp_path, dreamplace_default_config, monkeypatch):
    values = {
        "flow_kind": "sizing",
        "place_io_engine": "ecc",
        "timing_rc_mode": "gr",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "cell_model_schema": "main_id_arc_offset_piecewise_linear",
        "piecewise_gradient_mode": "native_piecewise",
        "timing_surrogate_mode": "mixed",
    }
    parsed, errors = parse_toml_params({"step": {"placement": {"place": values}}})
    assert errors == []
    step_params = build_step_params(resolve_parameters(toml_overrides=parsed)[0])
    path = tmp_path / "dreamplace.json"
    path.write_text(json.dumps(dreamplace_default_config))
    apply_config_overrides(
        {"dreamplace": path}, step_parameter_view({"step_params": step_params}, "placement")
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="clocked"),
        config={"dreamplace": path},
    )
    workspace.pdk.spef = tmp_path / "stale.spef"
    workspace.config[StepEnum.RCX.value] = tmp_path / "rcx.json"
    monkeypatch.setattr(workspace.flow, "has_step", lambda _step: True)
    step = EccStep(
        name=StepEnum.PLACEMENT.value,
        data=EccData(steps={StepEnum.PLACEMENT.value: tmp_path / "pl"}),
        directory=tmp_path / "placement",
    )
    step_config = tmp_path / "placement" / "config" / "dreamplace_ecc.json"
    step_config.parent.mkdir(parents=True)
    step_config.write_text(path.read_text())
    module = DreamplaceModule(workspace, step, None, None, None, None, None)
    actual = module._build_params(FakeParams, mode=DreamplaceRunMode.PLACEMENT)
    assert {key: getattr(actual, key) for key in values} == {
        **values,
        "place_io_engine": "eccdb",
        "timing_surrogate_mode": "surrogate_only",
    }
    assert (actual.design_inputs["spef"], actual.design_inputs["rcx_config"]) == ("", "")
    geometry = module._build_params(FakeParams, mode=DreamplaceRunMode.LEGALIZATION)
    assert (geometry.timing_rc_mode, geometry.with_sta) == ("placement", 0)


def test_placement_rc_clears_stale_pdk_spef_and_rcx_config(tmp_path):
    from types import SimpleNamespace

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="clocked"))
    workspace.pdk.spef = tmp_path / "stale.spef"
    workspace.config[StepEnum.RCX.value] = tmp_path / "rcx.json"
    step = EccStep(
        name=StepEnum.PLACEMENT.value,
        data=EccData(steps={StepEnum.PLACEMENT.value: tmp_path / "pl"}),
        directory=tmp_path / "placement",
    )
    module = DreamplaceModule(workspace, step, None, None, None, None, None)
    params = SimpleNamespace(
        timing_rc_mode="placement",
        num_threads=2,
        design_inputs={
            "spef": str(tmp_path / "existing.spef"),
            "spef_path": str(tmp_path / "stale_path.spef"),
            "rcx_config": str(tmp_path / "stale_rcx.json"),
        },
    )
    design_inputs = module._ecc_design_inputs(params)
    assert (design_inputs["spef"], design_inputs["rcx_config"]) == ("", "")
    assert "spef_path" not in design_inputs


@pytest.mark.parametrize(
    "override",
    [
        {"gpu": 1},
        {"gpugr_backend": "cuda"},
        {"flow_kind": "joint"},
        {"place_io_engine": "openroad"},
        {"placement_sizing_mode": "joint"},
    ],
)
def test_gr_rejects_unqualified_flows(override, dreamplace_default_config):
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        **override,
    }
    with pytest.raises(ValueError, match="GR timing"):
        resolve_flow_config(config, explicit_keys=tuple(config))


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("auto", "cpu_pr_mt"), ("cpu_pr", "cpu_pr"), ("cpu_pr_mt", "cpu_pr_mt")],
)
def test_gr_routing_stays_on_cpu(requested, expected, dreamplace_default_config, monkeypatch):
    import torch
    from dreamplace.flows.config.resolver import resolve_flow_config

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "gpugr_backend": requested,
    }
    resolved = resolve_flow_config(config, explicit_keys=tuple(config))
    assert {key: resolved[key] for key in ("gpu", "gpugr_backend")} == {
        "gpu": 0,
        "gpugr_backend": expected,
    }


@pytest.mark.parametrize(
    ("steps", "parameterization", "execution", "dynamics"),
    [
        (0, "logits", "continuous_only", "discrete_gradient_topk"),
        (3, "real_size", "warmup_to_discrete", "none"),
    ],
)
def test_gr_sizing_resolves_diff_sizing_continuous_steps(
    steps, parameterization, execution, dynamics, dreamplace_default_config
):
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "gpugr_final_eval_flag": 0,
        "enable_net_weighting": 0,
        "pin2pin_net_weighting": 0,
        "diff_sizing_continuous_steps": steps,
        "timing_action_gradient_mode": "off",
    }

    resolved = resolve_flow_config(config, explicit_keys=tuple(config))

    assert {
        key: resolved[key]
        for key in (
            "diff_sizing_continuous_steps",
            "sizing_parameterization",
            "real_size_execution_mode",
            "real_size_warmup_steps",
            "continuous_size_dynamics_mode",
        )
    } == {
        "diff_sizing_continuous_steps": steps,
        "sizing_parameterization": parameterization,
        "real_size_execution_mode": execution,
        "real_size_warmup_steps": steps,
        "continuous_size_dynamics_mode": dynamics,
    }


@pytest.mark.parametrize("timing_device", ["cpu", "cuda"])
def test_gr_sizing_lut_action_uses_real_size_discrete_owner(
    dreamplace_default_config,
    timing_device,
):
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "gpugr_final_eval_flag": 0,
        "enable_net_weighting": 0,
        "pin2pin_net_weighting": 0,
        "diff_sizing_continuous_steps": 0,
        "timing_action_gradient_mode": "lut_action",
        "timing_propagation_device": timing_device,
    }

    resolved = resolve_flow_config(config, explicit_keys=tuple(config))

    assert {
        key: resolved[key]
        for key in (
            "sizing_parameterization",
            "real_size_execution_mode",
            "real_size_warmup_steps",
            "continuous_size_dynamics_mode",
            "timing_propagation_device",
        )
    } == {
        "sizing_parameterization": "real_size",
        "real_size_execution_mode": "continuous_only",
        "real_size_warmup_steps": 0,
        "continuous_size_dynamics_mode": "none",
        "timing_propagation_device": timing_device,
    }


def test_gr_sizing_lut_action_rejects_continuous_warmup(
    dreamplace_default_config,
):
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "gpugr_final_eval_flag": 0,
        "enable_net_weighting": 0,
        "pin2pin_net_weighting": 0,
        "diff_sizing_continuous_steps": 3,
        "timing_action_gradient_mode": "lut_action",
    }

    with pytest.raises(ValueError, match="diff_sizing_continuous_steps=0"):
        resolve_flow_config(config, explicit_keys=tuple(config))


@pytest.mark.parametrize("steps", [-1, 1001, 1.5, True])
def test_gr_sizing_rejects_invalid_diff_sizing_continuous_steps(steps, dreamplace_default_config):
    from dreamplace.flows.config.resolver import resolve_flow_config

    config = {
        **dreamplace_default_config,
        "flow_kind": "sizing",
        "timing_rc_mode": "gr",
        "place_io_engine": "ecc",
        "timing_opt_enabled": 0,
        "routability_opt_flag": 0,
        "l_shape_routability_flag": 0,
        "adjust_gpugr_area_flag": 0,
        "gpugr_final_eval_flag": 0,
        "enable_net_weighting": 0,
        "pin2pin_net_weighting": 0,
        "diff_sizing_continuous_steps": steps,
    }

    with pytest.raises(ValueError, match="diff_sizing_continuous_steps"):
        resolve_flow_config(config, explicit_keys=tuple(config))
