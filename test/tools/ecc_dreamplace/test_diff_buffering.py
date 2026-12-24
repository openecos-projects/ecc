"""Config isolation and the native refresh/legalization boundary of diff buffering."""

import json
from types import SimpleNamespace

import pytest

from chipcompiler.data import (
    PDK,
    EccData,
    EccStep,
    OriginDesign,
    SkippableStepEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.rtl2gds.builder import build_flow_range
from chipcompiler.tools.ecc import phase_actions
from chipcompiler.tools.ecc_dreamplace import builder
from chipcompiler.tools.ecc_dreamplace.diff_buffering import (
    finalize_diff_buffering,
    prepare_drive_table,
)


def test_placement_candidate_mode_expands_internal_lane_settings():
    config, internal_keys = builder._apply_placement_buffering_profile(
        {"buffering_mode": "candidate"}
    )

    assert config == {
        "buffering_mode": "candidate",
        "buffering_segment_strategy": "continuous",
        "buffering_candidate_strategy": "discrete_net_gradient",
        "buffering_candidate_policy": "rebuffer_sites",
        "buffering_candidate_drive_type_mode": "fast_buffers",
        "timing_opt_buffering_rounds": 3,
        "buffering_fixed_buffer_master": "",
        "buffering_fixed_bsu_index": None,
    }
    assert internal_keys == {
        "buffering_segment_strategy",
        "buffering_candidate_strategy",
        "buffering_candidate_policy",
        "buffering_candidate_drive_type_mode",
        "timing_opt_buffering_rounds",
        "buffering_fixed_buffer_master",
        "buffering_fixed_bsu_index",
    }


def test_placement_range_connects_diff_opt_to_sizing():
    chain = build_flow_range("placement", "diff_sizing")
    assert [(step.value, tool) for step, tool, _state in chain] == [
        (StepEnum.PLACEMENT.value, "dreamplace"),
        (SkippableStepEnum.DIFF_OPT.value, "dreamplace"),
        (StepEnum.DIFF_SIZING.value, "dreamplace"),
    ]


def test_terminal_refresh_discards_virtual_model_before_legalization(monkeypatch, tmp_path):
    import dreamplace.NonLinearPlace as nonlinear

    calls = []
    commit = {
        "status": "accepted",
        "ok": True,
        "requested_action_count": 4,
        "accepted_action_count": 4,
        "rejected_action_count": 0,
        "failed_action_count": 0,
    }
    old = SimpleNamespace(
        last_buffering_lane_summary={
            "status": "completed",
            "commit": commit,
            "inner_loop": {"iterations": 2},
        }
    )
    timing = {"wns": -10.0, "tns": -20.0}

    class TerminalPlacer:
        def __init__(self, params, placedb, _timer):
            calls.append("new_placer")
            actual = {
                key: getattr(params, key)
                for key in [
                    "flow_kind",
                    "placement_sizing_mode",
                    "sizing_parameterization",
                    "global_place_flag",
                    "legalize_flag",
                    "enable_relaxed_buffer_timing",
                    "buffering_continuous_relaxed_optimization",
                ]
            }
            assert actual == {
                "flow_kind": "placement",
                "placement_sizing_mode": "place_only",
                "sizing_parameterization": "logits",
                "global_place_flag": 0,
                "legalize_flag": 1,
                "enable_relaxed_buffer_timing": False,
                "buffering_continuous_relaxed_optimization": 0,
            }
            assert placedb.cooptimization_geometry is None
            self.pos = [object()]
            self.op_collections = SimpleNamespace(legality_check_op=lambda _pos: True)

        def __call__(self, _params, _placedb):
            calls.append("legalize")
            return 1.0, 2.0, {}

        def run_sta_only(self, _params, _placedb):
            calls.append("sta")
            assert _params.timing_aggregation_mode == "hard"
            return float("inf"), float("inf"), {"timing_stage_summary": {"sta": timing}}

    def refresh(**kwargs):
        assert kwargs == {"refresh_mode": "full_rebuild", "rebuild_mode": "full_rebuild"}
        calls.append("refresh")
        return {"status": "ok"}

    engine = SimpleNamespace(
        params=SimpleNamespace(result_dir=str(tmp_path)),
        placedb=SimpleNamespace(cooptimization_geometry=object()),
        placer=old,
        _physical_mutation_backend=lambda: SimpleNamespace(refresh=refresh),
    )
    monkeypatch.setattr(nonlinear, "NonLinearPlace", TerminalPlacer)
    result = finalize_diff_buffering(engine)
    assert calls == ["refresh", "new_placer", "legalize", "sta"]
    assert engine.placer is not old
    assert {
        key: result[key]
        for key in [
            "status",
            "legal",
            "new_gp_optimizer_steps",
            "sizing_steps",
            "virtual_count",
            "final_timing",
        ]
    } == {
        "status": "ok",
        "legal": True,
        "new_gp_optimizer_steps": 0,
        "sizing_steps": 0,
        "virtual_count": 0,
        "final_timing": timing,
    }
    assert json.loads((tmp_path / "diff_buffering_summary.json").read_text()) == result


def test_prepare_drive_table_rejects_missing_strengths(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        pdk=PDK(
            name="test_pdk",
            buffers=["BUFX1", "BUFX2"],
            buffer_drive_strengths={"BUFX1": 1.0},
        ),
    )
    step = EccStep(
        name=SkippableStepEnum.DIFF_OPT.value,
        data=EccData(
            dir=tmp_path / "data", steps={SkippableStepEnum.DIFF_OPT.value: tmp_path / "work"}
        ),
        directory=tmp_path / "diff_opt",
    )
    with pytest.raises(ValueError, match="missing buffer_drive_strengths for: BUFX2"):
        prepare_drive_table(workspace, step, {})


@pytest.mark.parametrize(
    "bad_commit",
    [
        {"status": "accepted", "ok": True, "requested_action_count": 4, "accepted_action_count": 3},
        {"status": "accepted", "ok": True, "accepted_action_count": 4},
        {
            "status": "accepted",
            "ok": True,
            "requested_action_count": 4,
            "accepted_action_count": 4,
            "rejected_action_count": 1,
        },
        {
            "status": "accepted",
            "ok": True,
            "requested_action_count": 1.9,
            "accepted_action_count": 1.9,
            "rejected_action_count": 0,
            "failed_action_count": 0,
        },
        {
            "status": "accepted",
            "ok": True,
            "requested_action_count": 1,
            "accepted_action_count": 1,
            "rejected_action_count": 0.5,
            "failed_action_count": 0,
        },
        {
            "status": "accepted",
            "ok": True,
            "action_count": True,
            "accepted_count": True,
            "rejected_count": False,
            "failed_count": False,
        },
        {
            "status": "accepted",
            "ok": True,
            "requested_action_count": None,
            "action_count": 2,
            "accepted_action_count": 2,
        },
        {
            "status": "skipped",
            "ok": False,
        },
        {
            "status": "skipped",
            "requested_action_count": 0,
            "accepted_action_count": 0,
            "rejected_count": 1,
        },
        {
            "status": "skipped",
            "requested_action_count": 0,
            "accepted_action_count": 0,
            "failed_action_count": 0.5,
        },
        {
            "status": "skipped",
            "requested_action_count": 0,
            "accepted_action_count": 0,
            "topology_mutated": True,
        },
        {"status": "failed", "ok": False, "rejected_action_count": 1},
    ],
)
def test_finalize_diff_buffering_rejects_incomplete_or_failed_commits(tmp_path, bad_commit):
    refresh_called = False

    def refresh(**_kwargs):
        nonlocal refresh_called
        refresh_called = True
        return {"status": "ok"}

    engine = SimpleNamespace(
        params=SimpleNamespace(result_dir=str(tmp_path)),
        placedb=SimpleNamespace(cooptimization_geometry=object()),
        placer=SimpleNamespace(
            last_buffering_lane_summary={
                "status": "completed",
                "commit": bad_commit,
                "inner_loop": {},
            }
        ),
        _physical_mutation_backend=lambda: SimpleNamespace(refresh=refresh),
    )
    with pytest.raises(RuntimeError):
        finalize_diff_buffering(engine)
    assert not refresh_called


def test_finalize_diff_buffering_accepts_clean_skipped_commit_with_omitted_counts(
    monkeypatch, tmp_path
):
    import dreamplace.NonLinearPlace as nonlinear

    calls = []
    timing = {"wns": -1.0, "tns": -2.0}

    class TerminalPlacer:
        def __init__(self, params, placedb, _timer):
            self.pos = [object()]
            self.op_collections = SimpleNamespace(legality_check_op=lambda _pos: True)

        def __call__(self, _params, _placedb):
            return 1.0, 2.0, {}

        def run_sta_only(self, _params, _placedb):
            return float("inf"), float("inf"), {"timing_stage_summary": {"sta": timing}}

    engine = SimpleNamespace(
        params=SimpleNamespace(result_dir=str(tmp_path)),
        placedb=SimpleNamespace(cooptimization_geometry=object()),
        placer=SimpleNamespace(
            last_buffering_lane_summary={
                "status": "completed",
                "commit": {"status": "skipped"},
                "inner_loop": {},
            }
        ),
        _physical_mutation_backend=lambda: SimpleNamespace(
            refresh=lambda **kwargs: calls.append(kwargs) or {"status": "ok"}
        ),
    )
    monkeypatch.setattr(nonlinear, "NonLinearPlace", TerminalPlacer)
    result = finalize_diff_buffering(engine)
    assert result["status"] == "ok"
    assert len(calls) == 1


def test_phase_actions_requires_complete_diff_opt_buffer_commit(tmp_path):
    step_dir = tmp_path / "diff_opt"
    summary_path = step_dir / "data" / "diff_opt" / "diff_opt_summary.json"
    summary_path.parent.mkdir(parents=True)

    summary_path.write_text(
        json.dumps(
            {
                "status": "ok",
                "flow_kind": "diff_opt",
                "legal": True,
                "commit": {
                    "status": "accepted",
                    "ok": True,
                    "requested_action_count": 4,
                    "accepted_action_count": 3,
                    "rejected_action_count": 1,
                    "failed_action_count": 0,
                },
            }
        )
    )
    step = EccStep(
        name=SkippableStepEnum.DIFF_OPT.value,
        directory=step_dir,
    )
    partial = phase_actions.phase_actions(step, tmp_path)
    assert "buffer_actions_accepted" not in partial

    summary_path.write_text(
        json.dumps(
            {
                "status": "ok",
                "flow_kind": "diff_opt",
                "legal": True,
                "commit": {
                    "status": "accepted",
                    "ok": True,
                    "requested_action_count": 4,
                    "accepted_action_count": 4,
                    "rejected_action_count": 0,
                    "failed_action_count": 0,
                },
            }
        )
    )
    complete = phase_actions.phase_actions(step, tmp_path)
    assert complete["buffer_actions_requested"] == 4
    assert complete["buffer_actions_accepted"] == 4


@pytest.mark.parametrize(
    "bad_skipped",
    [
        {"status": "skipped", "ok": False},
        {"status": "skipped", "rejected_count": 1},
        {"status": "skipped", "failed_action_count": 1},
        {"status": "skipped", "topology_mutated": True},
        {"status": "skipped", "requested_action_count": 0.5},
        {"status": "skipped", "accepted_count": False},
        {"status": "skipped", "requested_action_count": None, "action_count": 0},
    ],
)
def test_phase_actions_rejects_unclean_skipped_diff_opt_commit(tmp_path, bad_skipped):
    step_dir = tmp_path / "diff_opt"
    summary_path = step_dir / "data" / "diff_opt" / "diff_opt_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "status": "ok",
                "flow_kind": "diff_opt",
                "legal": True,
                "commit": bad_skipped,
            }
        )
    )
    step = EccStep(name=SkippableStepEnum.DIFF_OPT.value, directory=step_dir)
    assert "buffer_commit_skipped" not in phase_actions.phase_actions(step, tmp_path)


def test_phase_actions_accepts_clean_skipped_diff_opt_commit_with_omitted_counts(tmp_path):
    step_dir = tmp_path / "diff_opt"
    summary_path = step_dir / "data" / "diff_opt" / "diff_opt_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "status": "ok",
                "flow_kind": "diff_opt",
                "legal": True,
                "commit": {"status": "skipped"},
            }
        )
    )
    step = EccStep(name=SkippableStepEnum.DIFF_OPT.value, directory=step_dir)
    assert phase_actions.phase_actions(step, tmp_path)["buffer_commit_skipped"] is True
