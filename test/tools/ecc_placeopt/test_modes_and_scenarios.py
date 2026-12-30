import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools import ecc
from chipcompiler.tools.ecc_placeopt.config import write_step_config
from chipcompiler.tools.ecc_placeopt.fallback import cpu_arguments, cpu_staging_dir
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.scenarios import (
    ScenarioInputs,
    build_scenario_inputs,
    hold_libraries,
)
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities


@pytest.fixture
def plan_for(workspace, make_step):
    def build(name, *, clock_policy=False, scenarios=None, macro_tcl=None):
        return build_invocation_plan(
            workspace,
            make_step(name),
            binary="ecc-placeopt",
            placement_config={
                "target_density": 0.73,
                "macro_halo_x": 4,
                "macro_halo_y": 7,
                "gpu": 1,
                "gpugr_bottom_routing_layer": "M2",
                "gpugr_top_routing_layer": "M5",
            },
            optimization_config={"hold_stage": {"rc_mode": "global_routing"}},
            scenarios=scenarios or ScenarioInputs(),
            capabilities=PlaceOptCapabilities(supports_clock_policy=clock_policy),
            macro_tcl=macro_tcl,
        )

    return build


def _options(plan, name):
    return [
        value for flag, value in zip(plan.argv[1::2], plan.argv[2::2], strict=True) if flag == name
    ]


@pytest.mark.parametrize(
    ("step_name", "mode", "terminal", "capability"),
    [
        ("placement", "place_opt_unified", "legalize", "placement.global@1"),
        ("cts", "ccopt_unified", "post_cts", "clock.tree@1"),
        ("routing", "route_opt_unified", "detailed_route", "routing.detailed@1"),
        ("macro_placement", "macro_placement", "macro_placement", "placement.macro@1"),
    ],
)
def test_stage_intervals_and_config_files(
    workspace, plan_for, step_name, mode, terminal, capability
):
    macro = workspace.directory / "custom.tcl"
    plan = plan_for(step_name, macro_tcl=macro)
    assert (plan.mode, plan.expected_terminal_stage, plan.capability) == (
        mode,
        terminal,
        capability,
    )
    config_dir = workspace.directory / step_name / "config"
    placement = str(config_dir / "placement.json")
    stage_args = {
        "placement": (
            "--stop-after",
            "legalize",
            "--config",
            placement,
            "--set",
            "target_density=0.73",
            "--rt-config",
            str(workspace.config["routing"]),
        ),
        "cts": (
            "--resume-from",
            "cts",
            "--stop-after",
            "post_cts",
            "--enable-post-cts-opt",
            "1",
            "--cts-config",
            str(workspace.config["cts"]),
            "--cts-work-dir",
            str(plan.scratch_dir / "cts_work"),
        ),
        "routing": (
            "--resume-from",
            "global_route",
            "--stop-after",
            "detailed_route",
            "--enable-detailed-route",
            "1",
            "--dr-mode",
            "resident",
            "--rt-config",
            str(workspace.config["routing"]),
        ),
        "macro_placement": (
            "--config",
            placement,
            "--macro-tcl",
            str(macro),
            "--set",
            "macro_halo_x=4",
            "--set",
            "macro_halo_y=7",
        ),
    }
    assert plan.argv[: plan.argv.index("--db-config")] == (
        "ecc-placeopt",
        "--mode",
        mode,
        *stage_args[step_name],
    )
    assert "--spef" not in plan.argv
    assert _options(plan, "--sizer-config") == [str(config_dir / "optimization.json")]
    assert _options(plan, "--design") == ["core"]
    assert _options(plan, "--min-route-layer") == ["M2"]
    assert _options(plan, "--max-route-layer") == ["M5"]
    if step_name in {"cts", "routing"}:
        assert (plan.backend, plan.cpu_fallback_argv) == ("cpu", ())
        assert _options(plan, "--timing-rc-mode") == ["gr"]
    else:
        assert plan.backend == "gpu"
        assert plan.cpu_fallback_argv == (*plan.argv, "--set", "gpu=0")


@pytest.mark.parametrize("patch", [None, {"skew_bound": "0.04", "buffer_type": ["BUF_X4"]}])
def test_cts_step_config_and_work_dir_are_isolated(workspace, make_step, plan_for, patch):
    shared = workspace.directory / "config" / "cts_ecc.json"
    shared.parent.mkdir()
    baseline = tool_config(Path(ecc.__file__).parent / "configs", shared.name, workspace.pdk)
    shared.write_text(json.dumps(baseline))
    before = shared.read_bytes()
    workspace.config["cts"] = shared
    if patch is not None:
        workspace.parameters.data["config_overrides"] = {"cts": patch}

    fallback = plan_for("cts")
    assert _options(fallback, "--cts-config") == [str(shared)]
    step = make_step("cts")
    write_step_config(workspace, step)
    local = step.directory / "config" / "cts.json"
    assert json.loads(local.read_text()) == baseline | (patch or {})

    plan = plan_for("cts")
    assert _options(plan, "--cts-config") == [str(local)]
    for attempt in (fallback, plan):
        work_dir = attempt.scratch_dir / "cts_work"
        assert _options(attempt, "--cts-work-dir") == [str(work_dir)]
        assert not work_dir.is_relative_to(shared.parent)
    assert shared.read_bytes() == before


def test_cts_config_requires_a_json_object(workspace, make_step):
    workspace.config["cts"].write_text("[]")
    with pytest.raises(ValueError, match="CTS config must be an object"):
        write_step_config(workspace, make_step("cts"))


def test_cpu_arguments_relocate_cts_work_dir_and_preserve_config(workspace, plan_for):
    plan = plan_for("cts")
    staging = cpu_staging_dir(plan.scratch_dir, "retry")
    argv = cpu_arguments(plan.argv, plan.scratch_dir, staging)
    assert argv[argv.index("--cts-work-dir") + 1] == str(staging / "cts_work")
    assert argv[argv.index("--cts-config") + 1] == str(workspace.config["cts"])


@pytest.mark.parametrize("supports", [False, True])
def test_no_clock_placement_and_routing(workspace, plan_for, supports):
    workspace.parameters.data["_flow"] = {"no_clock": True}
    placement = plan_for("placement", clock_policy=supports)
    assert _options(placement, "--mode") == ["placement"]
    assert placement.expected_terminal_stage == "placement"
    assert "--stop-after" not in placement.argv
    assert _options(placement, "--clock-policy") == (["none"] if supports else [])
    routing = plan_for("routing", clock_policy=supports)
    assert routing.use_native_ecc_router is (not supports)
    if supports:
        assert _options(routing, "--clock-policy") == ["none"]
        assert _options(routing, "--mode") == ["route_opt_unified"]
    else:
        assert routing.argv == ()


@pytest.fixture
def io_views(workspace):
    root = workspace.pdk.root
    workspace.pdk.version = "v2"
    source = root / "pad_tt_v1p2_v3p0_25c_nldm.lib"
    cell = root / "cell_ff_v1p32_-40c_basic_nldm.lib"
    match = root / "pad_ff_v1p32_v3p30_m40c_nldm.lib"
    for path in (
        cell,
        source,
        match,
        root / "pad_ff_v1p32_v3p00_m40c_nldm.lib",
        root / "pad_ff_v1p32_v3p30_40c_nldm.lib",
        root / "other_ff_v1p32_v3p30_m40c_nldm.lib",
        root / "pad_ff_v1p2_v3p0_m40c_nldm.lib",
    ):
        path.touch()
    workspace.pdk.libs = [source]
    return cell, match


def test_ics55_min_corner_matches_both_rails_family_and_temperature(workspace, io_views, step):
    cell, match = io_views
    extra = cell.with_name("macro.lib")
    group = {"corner": "MIN", "path": [str(cell)], "min_path": [str(extra)]}
    assert hold_libraries(workspace.pdk, group) == [cell, match, extra]
    setup_cell = cell.with_name("cell_ss_v1p08_125c_basic_nldm.lib")
    setup_io = cell.with_name("pad_ss_v1p08_v2p70_125c_nldm.lib")
    setup_io.touch()
    setup_cell.touch()
    setup = {"corner": "MAX", "path": [str(setup_cell)]}
    workspace.config["sta"].write_text(json.dumps({"liberty": [setup, group]}))
    inputs = build_scenario_inputs(workspace, step)
    assert inputs.min_libs == (cell, match, extra)
    assert inputs.setup_libs == (setup_cell, setup_io)


def test_ambiguous_ff_view_requires_explicit_min_path(workspace, io_views):
    cell, match = io_views
    duplicate = match.with_name("pad_ff_v1p32_v3p3_m40c_nldm.lib")
    duplicate.touch()
    with pytest.raises(ValueError, match=r"2 matching FF IO libraries.*MIN path"):
        hold_libraries(workspace.pdk, {"path": [cell]})
    assert hold_libraries(workspace.pdk, {"path": [cell], "min_path": [match]}) == [cell, match]


def test_missing_ff_corner_is_actionable(workspace, io_views):
    cell, match = io_views
    match.unlink()
    with pytest.raises(ValueError, match=r"0 matching FF IO libraries.*MIN path"):
        hold_libraries(workspace.pdk, {"path": [cell]})
    with pytest.raises(ValueError, match="unique PlaceOpt hold FF corner"):
        hold_libraries(workspace.pdk, {"path": []})


def _receipt(path, mode):
    return {
        "mode": mode,
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def test_auto_captables_and_ordered_scenario_flags(workspace, step, plan_for):
    signoff_dir = workspace.pdk.root / "techfile/signoff"
    folder = workspace.pdk.root / "techfile/preRoute"
    signoff_dir.mkdir(parents=True)
    folder.mkdir(parents=True)
    late, early = folder / "demo_Cworst.captab", folder / "demo_Cbest.captab"
    for name, target in (("Cworst", late), ("Cbest", early)):
        (signoff_dir / f"demo_{name}.captab").write_text("SIGNOFF_2P5D_PATTERN_TABLE\n")
        target.write_text("# OpenCapTab 1.0\nFORMAT   OPEN_CAPTAB 1.0\nTEMP_C   25.0\n")
    workspace.config["rcx"].write_text(
        json.dumps(
            {
                "corners": [
                    {
                        "name": "Cworst",
                        "temperature": [-40, 125],
                        "captab_file": "techfile/signoff/demo_Cworst.captab",
                    },
                    {
                        "name": "Cbest",
                        "temperature": [-40, 125],
                        "captab_file": "techfile/signoff/demo_Cbest.captab",
                    },
                ]
            }
        )
    )
    workspace.pdk.dont_use = ["A", "B"]
    config = {
        "placeopt": {"auto_captbl": True, "dont_use": ["B", "C", "A"], "hold_margin_ns": 0},
        "vt_suffixes": ["_SVT"],
    }
    inputs = build_scenario_inputs(workspace, step, config)
    assert inputs == ScenarioInputs(
        setup_libs=tuple(workspace.pdk.libs),
        late_captbl=late,
        early_res_captbl=early,
        late_temp_c=125.0,
        early_temp_c=-40.0,
        dont_use=("A", "B", "C"),
        vt_suffixes=("_SVT",),
        hold_margin_ns=0.0,
        rc_provenance={
            "late": _receipt(late, "captbl"),
            "early": _receipt(early, "early_res_captbl"),
            "allow_rc_fallback": False,
        },
    )
    plan = plan_for("routing", scenarios=inputs)
    assert _options(plan, "--dont-use") == ["A", "B", "C"]
    assert _options(plan, "--captbl") == [str(late)]
    assert _options(plan, "--early-res-captbl") == [str(early)]
    assert _options(plan, "--hold-margin") == ["0.0"]


def test_explicit_relative_and_absolute_tables_override_auto_selection(workspace, step):
    late, early = workspace.pdk.root / "slow.tbl", workspace.directory / "early.tbl"
    late.write_bytes(b"slow")
    early.write_bytes(b"fast")
    inputs = build_scenario_inputs(
        workspace,
        step,
        {"placeopt": {"captbl": late.name, "early_captbl": str(early), "auto_captbl": True}},
    )
    assert (inputs.late_captbl, inputs.early_captbl, inputs.early_res_captbl) == (late, early, None)
    assert inputs.rc_provenance == {
        "late": _receipt(late, "captbl"),
        "early": _receipt(early, "early_captbl"),
        "allow_rc_fallback": False,
    }


def test_missing_tables_require_opt_in_to_lef_rc(workspace, step):
    with pytest.raises(ValueError, match="allow_rc_fallback"):
        build_scenario_inputs(workspace, step, {"auto_captbl": True})
    inputs = build_scenario_inputs(
        workspace, step, {"auto_captbl": True, "allow_rc_fallback": True}
    )
    assert inputs.rc_provenance == {
        "late": {"mode": "lef_rc"},
        "early": {"mode": "lef_rc"},
        "allow_rc_fallback": True,
    }


def test_early_table_modes_are_mutually_exclusive(workspace, step):
    with pytest.raises(ValueError, match="early_captbl and early_res_captbl"):
        build_scenario_inputs(workspace, step, {"early_captbl": "a", "early_res_captbl": "b"})


@pytest.mark.parametrize("margin", [-0.01, float("nan"), float("inf"), float("-inf")])
def test_hold_margin_must_be_finite_and_nonnegative(workspace, step, margin):
    with pytest.raises(ValueError, match="finite and nonnegative"):
        build_scenario_inputs(workspace, step, {"placeopt": {"hold_margin_ns": margin}})


def test_non_ics55_uses_declared_min_models_in_order(workspace):
    cell, early = workspace.pdk.root / "cell.lib", workspace.pdk.root / "early.lib"
    assert hold_libraries(workspace.pdk, {"path": [str(cell)], "min_path": [str(early)]}) == [
        cell,
        early,
    ]


def test_relative_captable_requires_pdk_root(workspace, step):
    workspace.pdk.root = None
    with pytest.raises(ValueError, match="requires a PDK root"):
        build_scenario_inputs(workspace, step, {"captbl": "slow.tbl"})


def test_unknown_early_table_mode_is_rejected(workspace, step):
    with pytest.raises(ValueError, match="early_mode"):
        build_scenario_inputs(workspace, step, {"early_mode": "unrecognized"})


def test_sta_backend_selection_prefers_opensta_and_validates_capabilities(workspace, make_step):
    step = make_step("cts")
    opensta_caps = PlaceOptCapabilities(
        version="0.1.0",
        sta_backends=("opensta", "ista_inc"),
        opensta_linked=True,
    )
    ista_caps = PlaceOptCapabilities(
        version="0.1.0",
        sta_backends=("ista_inc",),
        opensta_linked=False,
    )

    auto_opensta = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"sta_backend": "auto"}},
        scenarios=ScenarioInputs(),
        capabilities=opensta_caps,
    )
    assert _options(auto_opensta, "--sta-backend") == ["opensta"]
    assert auto_opensta.effective_params["sta_backend"] == "opensta"

    explicit_ista = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"sta_backend": "ista_inc"}},
        scenarios=ScenarioInputs(),
        capabilities=opensta_caps,
    )
    assert _options(explicit_ista, "--sta-backend") == ["ista_inc"]

    auto_ista = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"sta_backend": "auto"}},
        scenarios=ScenarioInputs(),
        capabilities=ista_caps,
    )
    assert _options(auto_ista, "--sta-backend") == ["ista_inc"]

    with pytest.raises(ValueError, match="not supported"):
        build_invocation_plan(
            workspace,
            step,
            binary="ecc-placeopt",
            placement_config={"target_density": 0.6},
            optimization_config={"placeopt": {"sta_backend": "opensta"}},
            scenarios=ScenarioInputs(),
            capabilities=ista_caps,
        )


@pytest.mark.parametrize(("count", "expected"), [("5", "5"), (2, "2"), (None, "8")])
def test_only_routing_uses_rt_thread_number(workspace, plan_for, monkeypatch, count, expected):
    monkeypatch.delenv("ECC_THREADS")
    monkeypatch.setattr("chipcompiler.utility.threads._available_cpus", lambda: 12)
    workspace.config["routing"].write_text(json.dumps({"RT": {"-thread_number": count}}))
    assert _options(plan_for("placement"), "--rt-threads") == ["8"]
    routing = plan_for("routing")
    assert _options(routing, "--sta-threads") == ["8"]
    assert _options(routing, "--rt-threads") == [expected]
    monkeypatch.setenv("ECC_THREADS", "3")
    assert _options(plan_for("routing"), "--rt-threads") == ["3"]
