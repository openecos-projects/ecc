"""Frequency availability, overall/Reg2Reg Fmax extraction, and report rendering tests."""

import pytest

from chipcompiler.engine.signoff.report import TimingMetrics, extract_design_report_data
from chipcompiler.engine.signoff.report_text import format_text_report
from test.flow_fixture import step_fields


def _inputs(**overrides):
    steps = [
        {"state": "Success", "runtime": "0:00:18", **step_fields("synthesis", "yosys")},
        {"state": "Success", "runtime": "0:01:00", **step_fields("routing", "placeopt")},
    ]
    return {
        "design_name": "gcd",
        "pdk": "ics55",
        "parameters": {"Design": "gcd", "PDK": "ics55", "Frequency max [MHz]": 200.0},
        "flow": {"schema_version": 3, "steps": steps},
        "step_metrics": {},
        "step_summaries": {},
        "sta_corner_reports": {},
        "version_info": {"ecc": "0.1.0", "ecc_tools": "0.1.0"},
        **overrides,
    }


def _setup(wns: float = 1.0, **extra) -> dict:
    return {"summary": {"setup": {"wns": wns, **extra}}}


def _extract(**overrides):
    return extract_design_report_data(_inputs(**overrides))


def _m(mid: str, value, **extra) -> dict:
    return {"id": mid, "value": value, **extra}


def _sig(**groups) -> dict:
    return {"signoff_metrics": groups}


def _prov(res, metric: str):
    return next(p for p in res.provenance if p.metric == metric)


def _sm(sta=None, **extra):
    return {**({"sta": sta} if sta is not None else {}), **extra}


def _chk(expected, sta=None, rep=None, **kw):
    if sta is not None:
        kw["step_metrics"] = {"sta": sta, **kw.get("step_metrics", {})}
    if rep is not None:
        kw["sta_corner_reports"] = rep
    res = _extract(**kw)
    assert (res.timing.fmax_mhz, res.timing.reg2reg_fmax_mhz) == expected


_PS = "POST_SYNTHESIS"
_A_BAD = {"frequency_mhz": -1, "reg2reg_frequency_mhz": 240.0}
_B_OK = {"frequency_mhz": 180.0, "reg2reg_frequency_mhz": 270.0}
_A_NULL = {"reg2reg_frequency_mhz": None}
_COV_A = {"coverage": {"unparseable_corners": ["A"]}}
_M_A = {"id": "sta_reg2reg_frequency_mhz", "value": 240.0, "corner": "A"}
_M_UNATTR = {"id": "sta_reg2reg_frequency_mhz", "value": 240.0}


def _row(report: str, label: str) -> str:
    return next(line for line in report.splitlines() if line.lstrip().startswith(label))


def test_both_overall_and_reg2reg_fmax_render_distinct_rows():
    f_ok = {"status": "pass", "minimum_mhz": 185.0}
    r_ok = {"status": "pass", "minimum_mhz": 245.5}
    data = _extract(
        step_metrics=_sm(
            {
                "metrics": [
                    _m("sta_frequency_mhz", 185.0, unit="MHz"),
                    _m("sta_reg2reg_frequency_mhz", 245.5, unit="MHz"),
                ],
                "sta": _sig(frequency=f_ok, reg2reg_frequency=r_ok),
            }
        )
    )
    assert (data.timing.fmax_mhz, data.timing.reg2reg_fmax_mhz) == (185.0, 245.5)
    report = format_text_report(data)
    achieved, reg2reg = _row(report, "Achieved Fmax"), _row(report, "Reg2Reg Fmax")
    assert "185 MHz" in achieved and "Max operating frequency" in achieved
    assert "245.50 MHz" in reg2reg and "Core reg-to-reg Fmax" in reg2reg
    assert all(len(line) <= 84 for line in report.splitlines())


@pytest.mark.parametrize(
    "kw",
    [
        {
            "step_metrics": _sm(
                {
                    "metrics": [_m("sta_reg2reg_frequency_mhz", 240.0, unit="MHz")],
                    "sta": _sig(frequency={"status": "unavailable"}),
                }
            )
        },
        {
            "step_metrics": _sm(
                {
                    "sta": _sig(
                        frequency={"status": "unavailable"},
                        reg2reg_frequency={"status": "pass", "minimum_mhz": 240.0},
                    )
                }
            )
        },
        {"step_summaries": _sm(_setup(1.2, frequency_mhz=None, reg2reg_frequency_mhz=240.0))},
        {
            "sta_corner_reports": {
                "MAX_125/RCworst": _setup(1.2, frequency_mhz=None, reg2reg_frequency_mhz=240.0),
                "MIN_m40/Cbest": _setup(2.1, frequency_mhz=None, reg2reg_frequency_mhz=310.0),
            }
        },
    ],
    ids=["qor_metrics", "signoff_summary", "direct_summary", "corner_reports"],
)
def test_reg2reg_fmax_surfaces_when_overall_frequency_is_null(kw):
    data = _extract(**kw)
    assert (data.timing.fmax_mhz, data.timing.critical_path_delay_ns) == (None, None)
    assert data.timing.reg2reg_fmax_mhz == 240.0
    report = format_text_report(data)
    achieved, reg2reg = _row(report, "Achieved Fmax"), _row(report, "Reg2Reg Fmax")
    assert "N/A" in achieved and "See Reg2Reg Fmax" in achieved
    assert "240 MHz" in reg2reg and "Core reg-to-reg Fmax" in reg2reg
    assert all(len(line) <= 84 for line in report.splitlines())


def test_direct_null_summary_and_nested_precedence_over_flat():
    direct = _extract(
        step_summaries=_sm(_setup(1.2, frequency_mhz=None, reg2reg_frequency_mhz=None))
    )
    assert (direct.timing.fmax_mhz, direct.timing.reg2reg_fmax_mhz) == (None, None)
    report = format_text_report(direct)
    assert "N/A" in _row(report, "Achieved Fmax") and "Max operating frequency" in _row(
        report, "Achieved Fmax"
    )
    assert "Reg2Reg Fmax" not in report
    c_max = "MAX_125/RCworst"
    flat_rep = {c_max: {**_setup(1.2, frequency_mhz=None), "frequency_mhz": 200.0}}
    assert _extract(sta_corner_reports=flat_rep).timing.fmax_mhz is None
    sta_mix = {
        **_setup(1.0, frequency_mhz=230.0, reg2reg_frequency_mhz=None),
        "frequency_mhz": 200.0,
        "reg2reg_frequency_mhz": 200.0,
    }
    nested_wins = _extract(step_metrics=_sm(sta_mix))
    assert (nested_wins.timing.fmax_mhz, nested_wins.timing.reg2reg_fmax_mhz) == (230.0, None)
    null_sum = _extract(
        step_metrics=_sm({"frequency_mhz": 200.0}),
        step_summaries=_sm(_setup(1.2, frequency_mhz=None)),
    )
    assert null_sum.timing.fmax_mhz is None


@pytest.mark.parametrize("bad_value", ["200", 0, -1, True, float("nan"), float("inf")])
def test_invalid_overall_and_reg2reg_frequency_rejected_without_provenance(bad_value):
    bad_ms = [_m("sta_frequency_mhz", bad_value), _m("sta_reg2reg_frequency_mhz", bad_value)]
    bad_rep = {
        "MAX_125/RCworst": _setup(1.2, frequency_mhz=bad_value, reg2reg_frequency_mhz=bad_value)
    }
    data = _extract(step_metrics=_sm({"metrics": bad_ms}), sta_corner_reports=bad_rep)
    assert (data.timing.fmax_mhz, data.timing.reg2reg_fmax_mhz) == (None, None)
    assert not any(item.metric in {"Achieved Fmax", "Reg2Reg Fmax"} for item in data.provenance)
    assert "Reg2Reg Fmax" not in format_text_report(data)


def test_reg2reg_fmax_excludes_post_synthesis_and_honors_unavailable_status():
    ps_rep = {"POST_SYNTHESIS": _setup(1.0, frequency_mhz=None, reg2reg_frequency_mhz=150.0)}
    assert _extract(sta_corner_reports=ps_rep).timing.reg2reg_fmax_mhz is None
    unavail_sig = _sig(reg2reg_frequency={"status": "unavailable", "minimum_mhz": None})
    unavailable = _extract(
        step_metrics=_sm({"metrics": [_m("sta_reg2reg_frequency_mhz", 240.0)], "sta": unavail_sig}),
        sta_corner_reports={"MAX_125/RCworst": _setup(1.0, reg2reg_frequency_mhz=240.0)},
    )
    assert unavailable.timing.reg2reg_fmax_mhz is None


def test_legacy_fmax_aliases_cross_source_corner_merge_and_hotspot_unavailable():
    for sta_payload, expected_src in (
        ({"sta_frequency_mhz": 175.0}, "sta_frequency_mhz"),
        ({"Fmax": 175.0}, "Fmax"),
        ({"metrics": [_m("frequency_mhz", 175.0)]}, "frequency_mhz"),
    ):
        data = _extract(step_metrics=_sm(sta_payload))
        prov = [p for p in data.provenance if p.metric == "Achieved Fmax"]
        assert data.timing.fmax_mhz == 175.0 and len(prov) == 1
        assert prov[0].source_metric_id == expected_src

    ok_sig = _sig(
        frequency={"status": "pass", "minimum_mhz": 180.0},
        reg2reg_frequency={"status": "pass", "minimum_mhz": 240.0},
    )
    unavail_sig = _sig(
        frequency={"status": "unavailable"}, reg2reg_frequency={"status": "unavailable"}
    )
    hotspot_unavail = _extract(step_metrics=_sm(ok_sig), step_hotspots=_sm({"sta": unavail_sig}))
    assert (hotspot_unavail.timing.fmax_mhz, hotspot_unavail.timing.reg2reg_fmax_mhz) == (
        None,
        None,
    )
    assert not any(
        p.metric in {"Achieved Fmax", "Reg2Reg Fmax"} for p in hotspot_unavail.provenance
    )
    c_max, c_min = "MAX_125/RCworst", "MIN_m40/Cbest"
    null_merge = _extract(
        step_metrics=_sm({"corners": {c_max: {"frequency_mhz": 175.0}}}),
        sta_corner_reports={c_max: _setup(1.2, frequency_mhz=None)},
    )
    assert null_merge.timing.fmax_mhz is None
    corner_prov = _extract(
        sta_corner_reports={
            c_max: _setup(1.0, frequency_mhz=180.0, reg2reg_frequency_mhz=240.0),
            c_min: _setup(1.5, frequency_mhz=210.0, reg2reg_frequency_mhz=310.0),
        }
    )
    assert (corner_prov.timing.fmax_mhz, corner_prov.timing.reg2reg_fmax_mhz) == (180.0, 240.0)
    fmax_p, r2r_p = _prov(corner_prov, "Achieved Fmax"), _prov(corner_prov, "Reg2Reg Fmax")
    assert (fmax_p.corner, fmax_p.source_metric_id) == (c_max, "summary.setup.frequency_mhz")
    assert (r2r_p.corner, r2r_p.source_metric_id) == (c_max, "summary.setup.reg2reg_frequency_mhz")


@pytest.mark.parametrize(
    "setup_payload",
    [
        {"wns": 1.0, "frequency_mhz": 210.0, "reg2reg_frequency_mhz": None},
        {"wns": 1.0, "frequency_mhz": 210.0},
    ],
    ids=["comb_null_reg2reg", "legacy_without_reg2reg"],
)
def test_comb_or_legacy_overall_fmax_omits_reg2reg_row(setup_payload):
    data = _extract(sta_corner_reports={"MAX_125/RCworst": {"summary": {"setup": setup_payload}}})
    assert (data.timing.fmax_mhz, data.timing.reg2reg_fmax_mhz) == (210.0, None)
    report = format_text_report(data)
    assert "210 MHz" in _row(report, "Achieved Fmax")
    assert "Reg2Reg Fmax" not in report
    assert all(len(line) <= 84 for line in report.splitlines())


def test_timing_metrics_preserves_positional_constructor_fields():
    timing = TimingMetrics(5.0, 200.0, 185.0, 160.0, 6.25)
    assert timing.suggested_frequency_mhz == 160.0
    assert (timing.suggested_period_ns, timing.reg2reg_fmax_mhz) == (6.25, None)


def test_legacy_nested_aliases_split_signoff_sources_null_corner_override_and_no_mutation():
    for sta_payload in (
        {"sta": {"frequency_mhz": 175.0}},
        {"summary": {"setup": {"Frequency MHz": 175.0}}},
        {"metrics": [_m("custom", 175.0, display_name="summary.setup.frequency_mhz")]},
        {"sta_frequency_mhz": 175.0, "frequency_mhz": 190.0},
    ):
        data = _extract(step_metrics=_sm(sta_payload))
        assert data.timing.fmax_mhz == 175.0 and _prov(data, "Achieved Fmax").value == 175.0

    for sta_payload in (
        {"metrics": [_m("sta_frequency_mhz", 175.0)]},
        {"sta_frequency_mhz": 175.0},
        {"sta": _sig(frequency={"status": "pass", "minimum_mhz": 175.0})},
    ):
        res = _extract(
            step_metrics=_sm(sta_payload),
            sta_corner_reports={"MAX_125/RCworst": _setup(1.0, frequency_mhz=None)},
        )
        assert res.timing.fmax_mhz is None

    split = _extract(
        step_metrics=_sm(_sig(frequency={"status": "pass", "minimum_mhz": 185.0})),
        step_summaries=_sm(_sig(reg2reg_frequency={"status": "pass", "minimum_mhz": 245.0})),
    )
    assert (split.timing.fmax_mhz, split.timing.reg2reg_fmax_mhz) == (185.0, 245.0)
    orig_corner = _setup(1.0, frequency_mhz=185.0)
    data = _extract(
        step_metrics=_sm({"corners": {"MAX_125/RCworst": orig_corner}}),
        sta_corner_reports={"MAX_125/RCworst": _setup(1.0, frequency_mhz=200.0)},
    )
    assert data.timing.fmax_mhz == 200.0
    assert orig_corner["summary"]["setup"]["frequency_mhz"] == 185.0


def test_unparseable_corners_and_explicit_null_aliases_block_fallback():
    bad_corner = _setup(1.0, frequency_mhz=-1, reg2reg_frequency_mhz=240.0)
    unparseable = _extract(
        step_metrics=_sm({"sta": _sig(**_COV_A)}), sta_corner_reports={"A": bad_corner}
    )
    assert unparseable.timing.reg2reg_fmax_mhz is None
    assert not any(p.metric == "Reg2Reg Fmax" for p in unparseable.provenance)
    assert _extract(sta_corner_reports={"A": bad_corner}).timing.reg2reg_fmax_mhz is None

    for sta_payload in (
        {"metrics": [_m("sta_frequency_mhz", None, unit="MHz")]},
        {"sta": {"frequency_mhz": None}},
        {"sta": {"sta_frequency_mhz": None}},
        {"Fmax": None},
    ):
        blocked = _extract(step_metrics=_sm(sta_payload, routing={"fmax": 321.0}))
        assert blocked.timing.fmax_mhz is None and not any(
            p.metric == "Achieved Fmax" for p in blocked.provenance
        )

    rejected = _extract(
        step_metrics={"routing": {"fmax": 321.0}},
        sta_corner_reports={"A": _setup(1.0, frequency_mhz=None, reg2reg_frequency_mhz=-1)},
    )
    assert (rejected.timing.fmax_mhz, rejected.timing.reg2reg_fmax_mhz) == (None, None)
    assert not any(p.metric in {"Achieved Fmax", "Reg2Reg Fmax"} for p in rejected.provenance)

    r2r_a_sig = {"status": "pass", "minimum_mhz": 240.0, "corner": "A"}
    rejected_stage = _extract(
        step_metrics=_sm({"metrics": [_M_A], "sta": _sig(**_COV_A, reg2reg_frequency=r2r_a_sig)})
    )
    assert rejected_stage.timing.reg2reg_fmax_mhz is None and not any(
        p.metric == "Reg2Reg Fmax" for p in rejected_stage.provenance
    )
    dict_val = _extract(
        sta_corner_reports={
            "A": _setup(1.0, frequency_mhz=None, reg2reg_frequency_mhz={"value": 250.0})
        }
    )
    assert (dict_val.timing.fmax_mhz, dict_val.timing.reg2reg_fmax_mhz) == (None, None)
    for sta_payload in (
        {"sta": _sig(**_COV_A)},
        {"sta": _sig(frequency={"status": "incomplete", "minimum_mhz": None})},
    ):
        for with_routing in (True, False):
            sm = _sm(sta_payload, **({"routing": {"fmax": 321.0}} if with_routing else {}))
            blocked = _extract(step_metrics=sm)
            assert blocked.timing.fmax_mhz is None and not any(
                p.metric == "Achieved Fmax" for p in blocked.provenance
            )

    corners_ab = {
        "A/RCworst": _setup(1.0, frequency_mhz=-1, reg2reg_frequency_mhz=240.0),
        "B/RCbest": _setup(1.2, frequency_mhz=None, reg2reg_frequency_mhz=270.0),
    }
    r2r_aw = {"status": "pass", "minimum_mhz": 240.0, "corner": "A/RCworst"}
    m_aw = _m("sta_reg2reg_frequency_mhz", 240.0, corner="A/RCworst")
    for sta_payload in (
        {"metrics": [m_aw], "sta": _sig(reg2reg_frequency=r2r_aw)},
        {"sta": _sig(reg2reg_frequency=r2r_aw)},
        {"Reg2Reg Frequency [MHz]": 240.0, "sta_worst_reg2reg_frequency_corner": "A/RCworst"},
    ):
        res = _extract(step_metrics=_sm(sta_payload), sta_corner_reports=corners_ab)
        assert (
            res.timing.fmax_mhz,
            res.timing.reg2reg_fmax_mhz,
            _prov(res, "Reg2Reg Fmax").corner,
        ) == (None, 270.0, "B/RCbest")

    for sta_payload in (
        {"summary.setup.frequency_mhz": 175.0},
        {"Summary": {"Setup": {"frequency_mhz": 175.0}}},
    ):
        res = _extract(step_metrics=_sm(sta_payload, routing={"fmax": 321.0}))
        assert res.timing.fmax_mhz == 175.0
    m_b_list = [
        _m("sta_frequency_mhz", 180.0, corner="B/RCbest"),
        _m("sta_reg2reg_frequency_mhz", 270.0, corner="B/RCbest"),
    ]
    cov_aw = _sig(coverage={"unparseable_corners": ["A/RCworst"]})
    _chk((180.0, 270.0), {"metrics": m_b_list, "sta": cov_aw})
    _chk(
        (None, None),
        rep={"MAX_125/RCworst": {"summary.setup.frequency_mhz": None}},
        step_metrics={"routing": {"fmax": 321.0}},
    )


def test_per_corner_attribution_and_superseded_candidates():
    m_b = _m("sta_reg2reg_frequency_mhz", 270.0, corner="B")
    m_ps = _m("sta_reg2reg_frequency_mhz", 240.0, corner=_PS)
    sign_b = {"reg2reg_frequency": {"status": "incomplete", "minimum_mhz": 270.0, "corner": "B"}}
    unavail = {"reg2reg_frequency": {"status": "unavailable"}}
    unavail_a = {"reg2reg_frequency": {"corner": "A", "status": "unavailable"}}
    masked_b = {
        **_setup(1.0, corner=_PS, frequency_mhz=123.0),
        "setup": {"corner": "B", "frequency_mhz": None, "reg2reg_frequency_mhz": 270.0},
    }
    flat_a = {"sta_reg2reg_frequency_mhz": 240.0, "sta_worst_reg2reg_frequency_corner": "A"}
    flat_b = {"reg2reg_frequency_mhz": 270.0, "sta_worst_reg2reg_frequency_corner": "B"}
    b_r2r = _setup(1.0, corner="B", frequency_mhz=None, reg2reg_frequency_mhz=270.0)
    b_bad_flat = {
        **_setup(1.0, frequency_mhz=None, reg2reg_frequency_mhz=270.0),
        "frequency_mhz": -1,
        "corner": "B",
    }
    cov_ps_a = {
        "corner": _PS,
        "signoff_metrics": {"coverage": {"corner": "A", "unparseable_corners": ["A"]}},
    }
    for sta, reports in (
        ({"metrics": [m_b], "sta": {"signoff_metrics": sign_b}}, {"A": _A_NULL}),
        ({"metrics": [_M_UNATTR], "sta": {"signoff_metrics": sign_b}}, {"A": _A_NULL}),
        ({"metrics": [m_ps], "sta": {"signoff_metrics": sign_b}}, {}),
        ({"corner": _PS, "metrics": [_M_UNATTR]}, {"B": _B_OK}),
        ({"corner": _PS, "signoff_metrics": unavail}, {"B": _B_OK}),
        ({**_setup(1.0, corner="A", reg2reg_frequency_mhz=None), "metrics": [_M_A]}, {"B": _B_OK}),
        (_setup(1.0, corner="A", **_A_BAD), {"B": _B_OK}),
        ({}, {"A": _setup(1.0, corner=_PS, reg2reg_frequency_mhz=110.0), "B": _B_OK}),
        ({"metrics": [{**_M_A, "value": None}, m_b]}, {"A": {"reg2reg_frequency_mhz": 300.0}}),
        ({"metrics": [{**_M_A, "value": -1}, m_b]}, {"A": {"reg2reg_frequency_mhz": 300.0}}),
        ({"metrics": [_M_A, m_b], "signoff_metrics": unavail_a}, {}),
        ({"signoff_metrics": unavail_a}, {"A": {"reg2reg_frequency_mhz": 220.0}, "B": _B_OK}),
        (b_bad_flat, {}),
        (
            {"corner": "B", **_setup(1.0, corner="A", reg2reg_frequency_mhz=240.0)},
            {"A": _A_NULL, "B": _B_OK},
        ),
        ({"metrics": [_M_A]}, {"A": _A_NULL, "B": _B_OK}),
        ({"sta": {**flat_a, "signoff_metrics": _COV_A}}, {"B": _B_OK}),
        ({"signoff_metrics": _COV_A}, {"A": b_r2r}),
        (
            {"metrics": [_M_UNATTR], "signoff_metrics": {**_COV_A, **sign_b}},
            {"A": _A_BAD, "B": _B_OK},
        ),
        ({"metrics": [_M_UNATTR], "sta": {"signoff_metrics": sign_b}}, {"A": _A_NULL, "B": _B_OK}),
        ({"sta_worst_reg2reg_frequency_corner": "B", "corners": {"B": _B_OK, "A": _A_NULL}}, {}),
        ({"sta_worst_reg2reg_frequency_corner": "B", "corners": {"A": _A_NULL, "B": _B_OK}}, {}),
        (cov_ps_a, {"A": {"reg2reg_frequency_mhz": 240.0}, "B": _B_OK}),
    ):
        res = _extract(step_metrics=_sm(sta) if sta else {}, sta_corner_reports=reports)
        assert (res.timing.reg2reg_fmax_mhz, _prov(res, "Reg2Reg Fmax").corner) == (270.0, "B")
    for kw in (
        {
            "step_metrics": _sm({"metrics": [_M_A]}),
            "step_summaries": _sm({"signoff_metrics": {**_COV_A, **sign_b}}),
        },
        {
            "step_metrics": _sm(flat_a),
            "step_summaries": _sm(flat_b),
            "sta_corner_reports": {"A": _A_BAD, "B": _B_OK},
        },
        {"step_metrics": {"routing": {"fmax": 321.0}}, "sta_corner_reports": {"B": masked_b}},
        {"step_metrics": _sm(masked_b, routing={"fmax": 321.0})},
    ):
        res = _extract(**kw)
        assert (res.timing.reg2reg_fmax_mhz, _prov(res, "Reg2Reg Fmax").corner) == (270.0, "B")
    for masked_case in (
        {"step_metrics": _sm(masked_b, routing={"fmax": 321.0})},
        {"step_metrics": {"routing": {"fmax": 321.0}}, "sta_corner_reports": {"B": masked_b}},
    ):
        assert _extract(**masked_case).timing.fmax_mhz is None


def test_fallback_stages_and_postsyn_isolation():
    ps = _PS
    cts_ok = {"sta_frequency_mhz": 290.0, "sta_worst_frequency_corner": "MAX_125/RCworst"}
    rt_unavail = {
        "fmax": 321.0,
        "corner": "A",
        **_sig(frequency={"corner": "A", "status": "unavailable"}),
    }
    sta_ps_only = {
        ps: {"fmax": 120.0, "reg2reg_frequency_mhz": 130.0},
        **_sig(coverage={"unparseable_corners": [ps]}),
    }
    for fb_kw in (
        {
            "step_metrics": {
                "routing": {"sta_frequency_mhz": 310.0, "sta_worst_frequency_corner": ps},
                "cts": cts_ok,
            }
        },
        {
            "step_metrics": _sm(sta_ps_only, routing={"corner": ps, "fmax": 310.0}, cts=cts_ok),
            "step_summaries": {"routing": {"corner": "B"}},
        },
        {"step_metrics": {"routing": rt_unavail, "cts": cts_ok}},
        {
            "step_metrics": {"cts": cts_ok},
            "sta_corner_reports": {
                ps: _setup(-1.0, corner="A", frequency_mhz=120.0, reg2reg_frequency_mhz=150.0)
            },
        },
    ):
        fb = _extract(**fb_kw)
        assert (
            fb.timing.fmax_mhz,
            fb.timing.reg2reg_fmax_mhz,
            _prov(fb, "Achieved Fmax").corner,
        ) == (290.0, None, "MAX_125/RCworst")

    ps_wns, ps_val = {"value": -1.0, "corner": ps}, {"value": 120.0, "corner": ps}
    ps_metric = _m("sta_frequency_mhz", 123.0, display_name="Frequency [MHz]", corner=ps)
    ps_corners = {"A": _setup(-1.0, frequency_mhz=123.0, reg2reg_frequency_mhz=230.0)}
    ps_params = {
        "parameters": {"corner": ps, "clock_period": 10.0, "Frequency max [MHz]": 200.0},
        "frequency_target": 200.0,
    }
    for sta, rep, kw in (
        (None, {ps: _setup(-1.0)}, {}),
        ({"corner": ps, "setup_wns": -1.0}, None, {}),
        ({"corner": ps, "corners": ps_corners}, None, {}),
        (_setup(-1.0, corner=ps, clock_period=10.0), None, {}),
        ({"summary": {"setup": {"wns": ps_wns}}}, None, {}),
        ({"setup_wns": ps_wns}, None, {}),
        ({"metrics": [_m("sta_setup_wns", ps_wns)]}, None, {}),
        (None, None, ps_params),
        ({"corner": ps, "clock_period": 10.0}, None, {"step_summaries": _sm({"corner": "B"})}),
        (None, None, {"step_metrics": {"synthesis": {"corner": ps, "clock_period": 10.0}}}),
        ({"sta_worst_frequency_corner": ps, "Frequency [MHz]": 123.0}, None, {}),
        ({"sta_worst_frequency_corner": ps, "clock_period": 10.0}, None, {}),
        ({"metrics": [ps_metric]}, None, {}),
    ):
        _chk((200.0, None), sta, rep, **kw)

    rt = {"step_metrics": {"routing": {"fmax": 310.0}}}
    _chk((310.0, 240.0), {"sta_frequency_mhz": ps_val, "reg2reg_frequency_mhz": 240.0}, **rt)
    _chk(
        (310.0, 240.0),
        rep={"A": _setup(1.0, reg2reg_frequency_mhz=240.0, frequency_mhz=ps_val)},
        **rt,
    )


def test_cross_source_minima_and_wns_derivation():
    ps, a_bad, b_ok, m_a, m_unattr, cov_a = _PS, _A_BAD, _B_OK, _M_A, _M_UNATTR, _COV_A
    b_flat = {"B": {"frequency_mhz": 220.0}}

    def _b_sum(freq):
        return {"sta": _setup(1.0, corner="B", frequency_mhz=freq, reg2reg_frequency_mhz=270.0)}

    _chk((None, 270.0), rep=b_flat, step_summaries=_b_sum(None))
    _chk((None, None), rep=b_flat, step_summaries=_b_sum(-1))
    _chk((166.67, None), {"setup_wns": -1.0, "summary": {"setup": {"wns": 1.0}}})
    m_172 = {"id": "sta_frequency_mhz", "value": 172.0}
    _chk(
        (None, 240.0),
        {"metrics": [m_172], **_setup(1.0, frequency_mhz=None, reg2reg_frequency_mhz=240.0)},
    )
    _chk((None, None), _setup(1.0, **a_bad))
    _chk((180.0, 270.0), {"corner": ps, "signoff_metrics": cov_a}, {"A": b_ok})
    _chk((None, None), {"signoff_metrics": cov_a, "metrics": [m_unattr]}, {"A": a_bad})
    for null_sta in (
        {"frequency_mhz": None},
        _setup(1.0, frequency_mhz=None),
        {"metrics": [{**m_172, "value": None}]},
    ):
        for extra in ({}, {"C": {"frequency_mhz": None}}):
            _chk((185.0, None), null_sta, {"B": _setup(1.0, frequency_mhz=185.0), **extra})
    m_sta = {
        "Frequency [MHz]": 180.0,
        "sta_worst_frequency_corner": "A",
        "Reg2Reg Frequency [MHz]": 240.0,
        "sta_worst_reg2reg_frequency_corner": "B",
        "setup_wns": 1.0,
    }
    measured = _extract(step_metrics=_sm(m_sta))
    assert (
        measured.timing.target_frequency_mhz,
        measured.timing.fmax_mhz,
        measured.timing.reg2reg_fmax_mhz,
    ) == (200.0, 180.0, 240.0)
    assert (
        _extract(step_metrics=_sm({"total_power_mw": 12.0, "corner": ps})).power.total_power_mw
        == 12.0
    )
    b_wns, ps_low = _setup(-0.25), _setup(-1.0, frequency_mhz=120.0, reg2reg_frequency_mhz=150.0)
    for sta, rep in (
        (None, {"A": _setup(-1.0, corner=ps), "B": b_wns}),
        (None, {"post_synthesis": ps_low, "B": b_wns}),
        ({"signoff_metrics": cov_a}, {"A": _setup(-1.0), "B": _setup(-0.25, frequency_mhz=190.48)}),
        ({"corners": {"A": _setup(-1.0)}, "hold": {"wns": -2.0}}, {"A": b_wns}),
    ):
        r = _extract(step_metrics=_sm(sta), sta_corner_reports=rep)
        assert r.timing.suggested_frequency_mhz != 142.86 and r.timing.reg2reg_fmax_mhz is None
        assert (r.timing.fmax_mhz, r.timing.critical_path_delay_ns) == (round(1000 / 5.25, 2), 5.25)
    ca = {**_setup(1.0, corner="A", reg2reg_frequency_mhz=None), "reg2reg_frequency_mhz": 120.0}
    a_250, b_220 = (
        _setup(1.0, reg2reg_frequency_mhz=250.0),
        _setup(1.0, reg2reg_frequency_mhz=220.0),
    )
    _chk((250.0, 250.0), {**ca, "corner": "A"}, {"A": a_250})
    _chk((250.0, 220.0), {**ca, "corner": "A"}, {"A": a_250, "B": b_220})
    min_b = _extract(
        step_metrics=_sm({"metrics": [{**m_a, "value": 250.0}]}),
        sta_corner_reports={"A": a_250, "B": b_220},
    )
    assert (min_b.timing.reg2reg_fmax_mhz, _prov(min_b, "Reg2Reg Fmax").corner) == (220.0, "B")
    # Multi-corner min across step_metrics/step_summaries, stage-rejected WNS, & routing corners.
    sum_b = _extract(
        step_metrics=_sm({"metrics": [{**m_a, "value": 270.0}]}),
        step_summaries=_sm(
            _setup(-0.4, corner="B", frequency_mhz=150.0, reg2reg_frequency_mhz=220.0)
        ),
    )
    assert (
        sum_b.timing.fmax_mhz,
        sum_b.timing.reg2reg_fmax_mhz,
        _prov(sum_b, "Reg2Reg Fmax").corner,
    ) == (150.0, 220.0, "B")
    rt_fail = {"corner": "A", "clock_period": 10.0, "setup_wns": -1.0, "signoff_metrics": cov_a}
    rej_rt = _extract(
        step_metrics={"routing": rt_fail, "placement": {"corner": "B", "setup_wns": -0.25}}
    )
    assert (rej_rt.timing.fmax_mhz, rej_rt.timing.critical_path_delay_ns) == (190.48, 5.25)
    for c_kw in ({}, {"corner": "A"}):
        s_nest = _setup(1.0, frequency_mhz=180.0, reg2reg_frequency_mhz=220.0, **c_kw)
        s_flat = {"sta_frequency_mhz": 250.0, "sta_reg2reg_frequency_mhz": 320.0, **c_kw}
        _chk((180.0, 220.0), s_flat, step_summaries=_sm(s_nest))
    _chk(
        (250.0, 320.0),
        {"corner": "A", **_setup(1.0, frequency_mhz=180.0, reg2reg_frequency_mhz=220.0)},
        {"A": {"frequency_mhz": 250.0, "reg2reg_frequency_mhz": 320.0}},
    )
    rt_c = {
        "corner": "A",
        "sta_frequency_mhz": 300.0,
        "corners": {"A": _setup(0.1, frequency_mhz=175.0)},
    }
    assert _extract(step_metrics={"routing": rt_c, "cts": {"fmax": 260.0}}).timing.fmax_mhz == 175.0


def test_wrapped_records_corner_precedence_alias_minima_and_case_insensitive_hold():
    ps = _PS
    wrap = _extract(step_metrics=_sm({"sta_frequency_mhz": {"value": 185.0, "corner": "A"}}))
    assert (wrap.timing.fmax_mhz, _prov(wrap, "Achieved Fmax").corner) == (185.0, "A")
    assert _extract(step_metrics=_sm({"fmax": {"value": 185.0}})).timing.fmax_mhz == 185.0
    _chk(
        (200.0, None),
        {"corner": "A", "sta_worst_reg2reg_frequency_corner": ps, "Reg2Reg Frequency [MHz]": 123.0},
    )
    _chk((200.0, None), {"corner": "A", "sta_worst_setup_corner": ps, "setup_wns": -1.0})
    rej_b = {
        "corner": "A",
        "sta_worst_frequency_corner": "B",
        "Frequency [MHz]": 123.0,
        "signoff_metrics": {"coverage": {"unparseable_corners": ["B"]}},
    }
    _chk((None, None), rej_b)
    for bad_cov in ({"coverage": {"unparseable_corners": 1}}, {"corners": 1}):
        _chk((200.0, None), {"signoff_metrics": bad_cov})
    for sta in (
        {"sta_frequency_mhz": 300.0, "frequency_mhz": 100.0},
        {"metrics": [_m("sta_frequency_mhz", 300.0)], "frequency_mhz": 100.0},
    ):
        res = _extract(step_metrics=_sm(sta), sta_corner_reports={"B": {"frequency_mhz": 200.0}})
        assert (res.timing.fmax_mhz, _prov(res, "Achieved Fmax").corner) == (200.0, "B")
    for label in ("hold", "Hold", "HOLD"):
        _chk(
            (225.0, None),
            {label: {"frequency_mhz": None, "reg2reg_frequency_mhz": 145.0}},
            step_metrics={"routing": {"fmax": 225.0}},
        )
    sta_unp = {"corner": _PS, **_sig(corners=[{"sta_corner": "A", "availability": "unparseable"}])}
    _chk(
        (180.0, 270.0),
        sta_unp,
        {"A": {"frequency_mhz": 120.0, "reg2reg_frequency_mhz": 130.0}, "B": _B_OK},
    )
    m_f300 = _m("sta_frequency_mhz", 300.0, corner="A")
    m_r300 = _m("sta_reg2reg_frequency_mhz", 300.0, corner="A")
    _chk(
        (180.0, 180.0),
        {"metrics": [m_f300, m_r300]},
        step_summaries=_sm(_setup(1.0, frequency_mhz=180.0, reg2reg_frequency_mhz=180.0)),
    )
    _chk(
        (200.0, None),
        {"sta_worst_frequency_corner": _PS, "corners": {"A": {"frequency_mhz": 110.0}}},
    )
    _chk(
        (200.0, None),
        {
            "sta_worst_reg2reg_frequency_corner": _PS,
            "corners": {"A": {"reg2reg_frequency_mhz": 110.0}},
        },
    )
