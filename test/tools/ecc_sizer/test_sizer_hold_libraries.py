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


@pytest.fixture
def min_group():
    return next(group for group in sta_config()["liberty"] if group["corner"] == "MIN")


@pytest.mark.parametrize(
    "primary, fast",
    [("tt_v1p20_v3p30_25c", "3p63"), ("ss_v1p08_v2p25_125c", "2p75")],
)
def test_hold_env_pairs_io_voltage_domain(hold_workspace, min_group, tmp_path, primary, fast):
    io = tmp_path / f"ic055l_gpio3p3v_cdg_{primary}_nldm.lib"
    io.touch()
    hold_workspace.pdk.libs.append(io)
    for suffix in ("v3p63_m40c", "v2p75_m40c", "v3p63_125c"):
        (tmp_path / f"ic055l_gpio3p3v_cdg_ff_v1p32_{suffix}_nldm.lib").touch()
    expected = tmp_path / f"ic055l_gpio3p3v_cdg_ff_v1p32_v{fast}_m40c_nldm.lib"
    _set_liberty(hold_workspace, [min_group])
    step = builder.build_step(
        hold_workspace, SkippableStepEnum.TIMING_OPT.value, Path("input.def"), Path("input.v")
    )
    builder.build_step_space(step)
    builder.build_step_config(hold_workspace, step)
    assert step.script.sizer_hold_env is not None
    assert [
        line
        for line in step.script.sizer_hold_env.read_text().splitlines()
        if line.startswith(("-lib ", "-minlib "))
    ] == [
        "-lib slow.lib",
        f"-lib {io}",
        *(f"-minlib {path}" for path in min_group["path"]),
        f"-minlib {expected}",
    ]


@pytest.mark.parametrize("field", ["path", "min_path"])
def test_hold_io_honors_selected_rc_group_and_early_override(
    hold_workspace, min_group, tmp_path, field
):
    _set_hold_corner(hold_workspace, "placement", "RCworst")
    primary = tmp_path / "pads_tt_v1p20_v3p30_25c_nldm.lib"
    explicit = tmp_path / "pads_ff_v1p32_v3p63_125c_nldm.lib"
    early = tmp_path / "macro_min.lib"
    hold_workspace.pdk.libs.append(primary)
    paths = {"path": list(min_group["path"]), "min_path": []}
    paths[field].append(str(explicit))
    paths["min_path"].append(str(early))
    exact = dict(min_group, rc_corner="RCworst", **paths)
    _set_liberty(hold_workspace, [min_group, exact])
    assert builder.min_corner_libs(hold_workspace) == [
        *map(Path, min_group["path"]),
        explicit,
        early,
    ]


@pytest.mark.parametrize("matches", [0, 2])
def test_hold_io_requires_one_matching_sibling(hold_workspace, min_group, tmp_path, matches):
    hold_workspace.pdk.libs.append(tmp_path / "pads_tt_v1p20_v3p30_25c_nldm.lib")
    (tmp_path / "pads_ff_v1p32_v2p75_m40c_nldm.lib").touch()
    (tmp_path / "other_ff_v1p32_v3p63_m40c_nldm.lib").touch()
    if matches:
        (tmp_path / "pads_ff_v1p32_v3p63_m40c_nldm.lib").touch()
        (tmp_path / "pads_ff_v1p32_v3p630_m40c_nldm.lib").touch()
    _set_liberty(hold_workspace, [min_group])
    with pytest.raises(ValueError, match=rf"{matches} matching FF IO.*sta.liberty MIN"):
        builder.min_corner_libs(hold_workspace)


def test_hold_io_uses_custom_min_corner_before_early_macro(hold_workspace, tmp_path):
    hold_workspace.pdk.libs.append(tmp_path / "pads_tt_v1p20_v3p30_25c_nldm.lib")
    custom = tmp_path / "pads_ff_v1p32_v3p63_85c_nldm.lib"
    custom.touch()
    (tmp_path / "pads_ff_v1p32_v3p63_m40c_nldm.lib").touch()
    std = Path("std_ff_v1p32_85c_basic_nldm.lib")
    early = Path("macro_min.lib")
    _set_liberty(
        hold_workspace,
        [{"corner": "MIN", "temperature": 85, "path": [str(std)], "min_path": [str(early)]}],
    )
    assert builder.min_corner_libs(hold_workspace) == [std, custom, early]


def test_hold_io_rejects_conflicting_min_rails(hold_workspace, min_group, tmp_path):
    hold_workspace.pdk.libs.append(tmp_path / "pads_tt_v1p20_v3p30_25c_nldm.lib")
    min_group["path"].append("std_ff_v1p10_-40c_basic_nldm.lib")
    _set_liberty(hold_workspace, [min_group])
    with pytest.raises(ValueError, match="Cannot infer a unique Sizer hold FF corner"):
        builder.min_corner_libs(hold_workspace)
