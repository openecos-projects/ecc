import pytest

from chipcompiler.engine import rerun
from chipcompiler.engine.flow.waiver import mark_step_skipped
from test.test_engine_rerun import _make_run_flow


class TestSelectedStepNames:
    @pytest.mark.parametrize(
        ("name", "replacement"),
        [
            ("preplace", "placement"),
            ("diff_opt", "placement"),
            ("diff_sizing", "placement"),
            ("legalization", "cts"),
            ("timing_optimization", "routing"),
            ("lec@timing_optimization", "routing"),
        ],
    )
    def test_retired_rerun_targets_give_migration_hint(self, tmp_path, name, replacement):
        flow = _make_run_flow(tmp_path, [(replacement, "Success")], {replacement: "placeopt"})
        with pytest.raises(ValueError, match=f"folded into '{replacement}'.*read-only"):
            rerun.selected_step_names(flow, only=name, force=True)

    def test_resume_selects_suffix_from_first_non_success(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow) == ["placement", "cts"]

    def test_resume_all_success_selects_nothing(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])

        assert rerun.selected_step_names(flow) == []

    def test_resume_skips_completed_pre_floorplan(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("pre_floorplan", "Success"),
                ("macro_placement", "Unstart"),
                ("post_floorplan", "Unstart"),
            ],
        )

        assert rerun.selected_step_names(flow) == ["macro_placement", "post_floorplan"]

    def test_resume_reexecutes_legacy_warning_steps(self, tmp_path):
        # The removed terminal Warning state (pre-rework synthesis LEC) is not
        # a finished state: a plain resume re-executes it and its suffix.
        flow = _make_run_flow(
            tmp_path,
            [
                ("synthesis", "Success"),
                ("lec", "Warning"),
                ("floorplan", "Success"),
                ("cts", "Success"),
            ],
        )

        assert rerun.selected_step_names(flow) == ["lec", "floorplan", "cts"]

    def test_only_legacy_warning_step_does_not_require_force(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("lec", "Warning")])

        assert rerun.selected_step_names(flow, only="lec") == ["lec"]

    def test_a_range_ending_at_a_step_keeps_its_inserted_check(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [
                ("placement", "Success"),
                ("cts", "Success"),
                ("lec@cts", "Success"),
                ("routing", "Success"),
            ],
            tools_by_name={"lec@cts": "kepler_formal"},
        )

        assert (
            rerun.selected_step_names(flow, from_step="placement", through="cts"),
            rerun.selected_step_names(flow, only="cts", force=True),
        ) == (["placement", "cts", "lec@cts"], ["cts"])

    def test_resume_still_selects_incomplete_suffix(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Incomplete"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow) == ["placement", "cts"]

    def test_resume_omits_deliberate_skip(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("lvs", "Incomplete"), ("post_route_lec", "Unstart"), ("routing", "Success")],
        )
        mark_step_skipped(flow.workspace, "post_route_lec", "formal difference in input netlist")

        assert rerun.selected_step_names(flow) == ["lvs", "routing"]
        assert rerun.bounded_resume_names(flow, "routing") == ["lvs", "routing"]

    def test_from_selects_suffix(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow, from_step="placement") == ["placement", "cts"]

    def test_from_through_selects_an_inclusive_bounded_range(self, tmp_path):
        flow = _make_run_flow(
            tmp_path,
            [("synthesis", "Success"), ("placement", "Success"), ("cts", "Success")],
        )

        assert rerun.selected_step_names(flow, from_step="placement", through="placement") == [
            "placement"
        ]

    def test_only_success_step_requires_force(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success")])

        assert rerun.selected_step_names(flow, only="placement") == []
        assert rerun.selected_step_names(flow, only="placement", force=True) == ["placement"]

    def test_unknown_step_lists_available_names(self, tmp_path):
        flow = _make_run_flow(tmp_path, [("placement", "Success"), ("cts", "Unstart")])

        with pytest.raises(ValueError, match="placement.*cts"):
            rerun.selected_step_names(flow, only="bogus")
