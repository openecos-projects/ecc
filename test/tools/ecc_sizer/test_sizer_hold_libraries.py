"""Sizer hold libraries must follow the RC-specific STA macro handoff."""

import json
from pathlib import Path

import pytest

from chipcompiler.data import PDK, SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc_sizer import builder
from test.tools.ecc.sta_requests import sta_config

from ._sizer_helpers import _sizer_runtime, _workspace


@pytest.fixture
def hold_workspace(tmp_path):
    workspace = _workspace(tmp_path)
    config = tool_config(
        Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc_sizer/configs",
        "sizer_ecc.json",
        PDK(name="ics55", version="v2"),
    )
    config_path = tmp_path / "sizer_ecc.json"
    config_path.write_text(json.dumps(config))
    workspace.config["sizer"] = config_path
    return workspace


def _set_liberty(workspace, groups):
    path = workspace.directory / "sta_ecc.json"
    path.write_text(json.dumps({"liberty": groups}))
    workspace.config[StepEnum.STA.value] = path


def _set_hold_corner(workspace, mode, rc):
    path = workspace.config["sizer"]
    config = json.loads(path.read_text())
    config["hold_stage"]["rc_mode"] = mode
    key = "global_routing_rc" if mode == "global_routing" else "placement_wire_rc"
    config["hold_stage"][key]["corner"] = f"MIN_m40/{rc}"
    path.write_text(json.dumps(config))


@pytest.mark.parametrize("mode", ["global_routing", "placement"])
@pytest.mark.parametrize("rc", ["Cbest", "Cworst"])
@pytest.mark.parametrize("reverse_groups", [False, True])
def test_hold_env_uses_selected_macro_models_after_the_base_libraries(
    hold_workspace, tmp_path, monkeypatch, mode, rc, reverse_groups
):
    workspace = hold_workspace
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    _set_hold_corner(workspace, mode, rc)
    base_paths = ["ff_std.lib", "ff_io.lib"]
    groups = [{"corner": "MIN", "path": base_paths}]
    for candidate in ("Cbest", "Cworst"):
        groups.append(
            {
                "corner": "MIN",
                "rc_corner": candidate,
                "path": base_paths + [f"macro_{candidate}.lib"],
                "min_path": [f"macro_{candidate}_min.lib"],
            }
        )
    _set_liberty(workspace, list(reversed(groups)) if reverse_groups else groups)
    expected = base_paths + [f"macro_{rc}.lib", f"macro_{rc}_min.lib"]

    assert builder.min_corner_libs(workspace) == [Path(path) for path in expected]

    step = builder.build_step(
        workspace,
        SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    builder.build_step_space(step)
    builder.build_step_config(workspace, step)

    assert step.script.sizer_hold_env is not None
    assert [
        line
        for line in step.script.sizer_hold_env.read_text().splitlines()
        if line.startswith(("-lib ", "-minlib "))
    ] == ["-lib slow.lib", *(f"-minlib {path}" for path in expected)]


def test_hold_libraries_use_generic_min_only_when_no_exact_rc_group(hold_workspace):
    _set_hold_corner(hold_workspace, "global_routing", "RCbest")
    _set_liberty(
        hold_workspace,
        [
            {"corner": "MIN", "rc_corner": "Cbest", "path": ["other_macro.lib"]},
            {"corner": "MIN", "path": ["ff.lib", "/abs/macro.lib"]},
        ],
    )

    assert builder.min_corner_libs(hold_workspace) == [Path("ff.lib"), Path("/abs/macro.lib")]


def test_hold_libraries_do_not_require_a_generic_min_group(hold_workspace):
    _set_hold_corner(hold_workspace, "global_routing", "Cbest")
    _set_liberty(
        hold_workspace,
        [{"corner": "MIN", "rc_corner": "Cbest", "path": ["ff.lib", "macro.lib"]}],
    )

    assert builder.min_corner_libs(hold_workspace) == [Path("ff.lib"), Path("macro.lib")]


def test_missing_selected_min_group_does_not_silently_skip_hold(hold_workspace):
    _set_hold_corner(hold_workspace, "global_routing", "Cbest")
    _set_liberty(
        hold_workspace,
        [{"corner": "MIN", "rc_corner": "RCworst", "path": ["other_macro.lib"]}],
    )

    with pytest.raises(
        ValueError, match="No STA Liberty group for Sizer hold corner MIN_m40/Cbest"
    ):
        builder.min_corner_libs(hold_workspace)


def test_ambiguous_hold_libraries_are_rejected(hold_workspace):
    _set_hold_corner(hold_workspace, "global_routing", "Cbest")
    group = {"corner": "MIN", "rc_corner": "Cbest", "path": ["macro.lib"]}
    _set_liberty(hold_workspace, [group, group])

    with pytest.raises(ValueError, match="Ambiguous STA Liberty groups for MIN/Cbest"):
        builder.min_corner_libs(hold_workspace)


def test_sizer_names_missing_early_ccs_model(hold_workspace, tmp_path):
    from chipcompiler.data.pdk.profiles import liberty_path

    path = tmp_path / liberty_path("HVT", "ff_v1p32_-40c", "ccs")
    _set_liberty(hold_workspace, [{"corner": "MIN", "path": ["ff.lib"], "min_path": [str(path)]}])
    with pytest.raises(ValueError, match="ics55-9t-ccs.*ecosup pdk add ccs"):
        builder.min_corner_libs(hold_workspace)
