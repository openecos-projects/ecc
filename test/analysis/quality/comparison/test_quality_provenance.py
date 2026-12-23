"""Comparison identity follows historical evidence, never a live installation."""

import json

import pytest

from chipcompiler.analysis.quality.comparison import compatibility, fingerprint
from chipcompiler.analysis.quality.comparison.provenance import match_context


def _read(ws):
    return {"fingerprint": fingerprint(ws)}


def test_moved_archives_and_corner_order_preserve_identity(archive):
    first, second = archive("old"), archive("copy")
    loaded = second.path / "sta/feature/sta.step.json"
    doc = json.loads(loaded.read_text())
    doc["sta"]["loaded_corners"].reverse()
    loaded.write_text(json.dumps(doc))
    second.snapshot["metrics"][0]["corner"] = "cold_m10/rc1"
    before = sorted(second.path.rglob("*"))
    left, right = _read(first), _read(second)
    assert match_context(left, right) == ("verified", [])
    assert left["fingerprint"]["proof"] != right["fingerprint"]["proof"]
    assert right["fingerprint"]["corners"] == {"sta_setup_wns": "cold_m10/rc1"}
    assert "/mounted" not in json.dumps(right)
    assert first.unchanged() and second.unchanged()
    assert sorted(second.path.rglob("*")) == before


@pytest.mark.parametrize(
    ("relative", "axis"),
    [
        ("origin/rtl/design.v", "inputs"),
        ("origin/filelist.f", "inputs"),
        ("origin/pre_CTS/budget.tcl", "constraints"),
        ("origin/post_CTS/budget.tcl", "constraints"),
    ],
)
def test_content_change_under_same_filename(archive, relative, axis):
    first, second = archive("first"), archive("second")
    (second.path / relative).write_text("new input")
    assert match_context(_read(first), _read(second)) == ("incompatible", [f"{axis}_changed"])


@pytest.mark.parametrize(
    ("axis", "change"),
    [
        ("design", lambda ws: ws.snapshot["workspaceSpec"]["design"].update(topModule="other")),
        ("pdk", lambda ws: ws.snapshot["workspaceSpec"]["pdk"].update(commit="e" * 40)),
        ("tools", lambda ws: ws.flow.update(build_commit="d" * 40)),
        ("tools", lambda ws: ws.flow["tools"].update(route_engine="9" * 64)),
        (
            "models",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][1].update(
                sha256=["1" * 64]
            ),
        ),
        (
            "corners",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"]["sta.signoff"][0].update(
                cold=["rc4"]
            ),
        ),
        (
            "seed",
            lambda ws: ws.snapshot["workspaceSpec"]["parameters"].update(
                {"place.random_seed": 200}
            ),
        ),
        ("metrics", lambda ws: ws.qor.update(schema_version=4)),
        ("constraints", lambda ws: ws.snapshot["parameters"].update(frequency_max=120)),
        ("flow", lambda ws: ws.flow.update(topology={"need": "new_data"})),
    ],
)
def test_context_axes_do_not_silently_mix_experiments(archive, axis, change):
    old, new = archive("old"), archive("new")
    change(new)
    reasons = [f"{axis}_changed"]
    if axis == "corners":
        reasons.append("corners_incomplete")
    assert match_context(_read(new), _read(old)) == ("incompatible", reasons)


def test_observed_release_is_not_a_build_and_absent_proof_never_matches(archive, monkeypatch):
    one, two = archive("left"), archive("right")
    for item in (one, two):
        item.flow.pop("build_commit")
        item.flow.pop("tools")
        item.snapshot["workspaceSpec"]["pdk"].pop("commit")
        item.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0].pop("sha256")
    expected = ("observational", ["models_incomplete", "pdk_incomplete", "tools_incomplete"])
    assert match_context(_read(one), _read(two)) == expected
    monkeypatch.setenv("ECC_BUILD_COMMIT", "a" * 40)
    assert match_context(_read(one), _read(two)) == expected
    two.started["ecc_version"] = "newer"
    assert compatibility(_read(one), _read(two)) == "incompatible"
    assert compatibility({}, {}) == "insufficient"


def test_different_activity_conditions_or_missing_corner_coverage(archive):
    old, new = archive("A"), archive("B")
    power = new.path / "power_analysis/feature/power_analysis.step.json"
    data = json.loads(power.read_text())
    data["vcd_sha256"] = "a" * 64
    power.write_text(json.dumps(data))
    assert match_context(_read(old), _read(new)) == ("incompatible", ["activity_changed"])

    fresh = archive("C")
    path = fresh.path / "sta/feature/sta.step.json"
    data = json.loads(path.read_text())
    data["sta"]["signoff_metrics"]["coverage"]["status"] = "partial"
    path.write_text(json.dumps(data))
    assert match_context(_read(old), _read(fresh)) == ("observational", ["corners_incomplete"])


def test_missing_foreign_oversize_and_changing_inputs_are_unusable(archive, tmp_path):
    from chipcompiler.analysis.quality.comparison.provenance import _ORIGIN_LIMIT

    safe, unsafe = archive("safe"), archive("unsafe")
    (unsafe.path / "origin/escape").symlink_to(tmp_path)
    expected = _read(safe)
    assert compatibility(expected, _read(unsafe)) == "insufficient"
    huge = archive("huge")
    with (huge.path / "origin/large.v").open("wb") as stream:
        stream.truncate(_ORIGIN_LIMIT + 1)
    assert compatibility(expected, _read(huge)) == "insufficient"
    missing = archive("missing")
    (missing.path / "origin/rtl/design.v").unlink()
    assert compatibility(expected, _read(missing)) == "insufficient"
    (safe.path / "origin/rtl/design.v").write_text("changed during review")
    assert not safe.unchanged()


def test_stale_snapshot_is_not_used(archive):
    fresh, stale = archive("fresh"), archive("stale")
    stale.snapshot["flow"]["run_id"] = "older"
    stale_id = _read(stale)
    assert "design" in stale_id["fingerprint"]["missing"]
    assert not stale_id["fingerprint"]["corners"]
    assert compatibility(_read(fresh), stale_id) != "verified"


def test_unrun_measurements_do_not_count_as_a_new_corner_or_tool(archive):
    current, partial = archive("current"), archive("failed")
    for step in partial.flow["steps"]:
        step.update(state="Unstart")
    for step in partial.snapshot["flow"]["steps"]:
        step.update(state="Unstart")
    grade, reasons = match_context(_read(current), _read(partial))
    assert grade == "observational"
    assert "metrics_incomplete" in reasons and "corners_incomplete" in reasons
    assert not any(reason.endswith("_changed") for reason in reasons)


def test_raw_activity_path_cannot_establish_activity_qualification(archive):
    trial = archive("active")
    path = trial.path / "power_analysis/feature/power_analysis.step.json"
    raw = json.loads(path.read_text())
    raw.pop("vcd_sha256")
    raw["vcd_used"] = "/private/pattern.vcd"
    path.write_text(json.dumps(raw))
    context = fingerprint(trial)
    assert context["unqualified"]["power_analysis_computed_total_uw"] == "activity_unverified"
    assert "/private" not in json.dumps(context)


def test_metric_methods_never_replace_the_actual_frozen_rtl_hash(archive):
    before, after = archive("origin"), archive("variant")
    (after.path / "origin/rtl/design.v").write_text("different design")
    options = {"revisions": {"sta": "v1"}, "metric_sources": {"sta_setup_wns": "sta/all"}}
    assert match_context(
        {"fingerprint": fingerprint(before, **options)},
        {"fingerprint": fingerprint(after, **options)},
    ) == ("incompatible", ["inputs_changed"])


@pytest.mark.parametrize(
    "synthetic,applicable,evaluated,expected",
    [
        (
            True,
            12,
            12,
            {"emir_ir_drop_ratio": "emir_synthetic", "emir_em_violation_count": "emir_synthetic"},
        ),
        (False, 0, 0, {"emir_em_violation_count": "emir_unqualified"}),
        (False, 12, 8, {"emir_em_violation_count": "emir_unqualified"}),
        (False, 12, 12, {}),
    ],
)
def test_emir_must_have_technology_and_nonempty_coverage(
    archive, synthetic, applicable, evaluated, expected
):
    feature = {
        "emir": {
            "technology_is_synthetic": synthetic,
            "exploratory": False,
            "supply_coverage": {
                "total_explicit_supply_power_w": 2.5,
                "power_side_analyzed_w": 2.5,
                "incomplete_supply_power_w": 0,
            },
            "em_summary": {"applicable": applicable, "evaluated": evaluated},
        }
    }
    ws = archive("supply", emir=feature)
    assert fingerprint(ws)["unqualified"] == expected


@pytest.mark.parametrize(
    "change",
    [
        "other_temperature",
        "other_rc",
        "duplicate",
        "wrong_summary",
        "no_library",
        "ambiguous",
        "unspecified_temperature",
        "missing_count",
        "invalid_group",
    ],
)
def test_matching_counts_do_not_establish_configured_sta_coverage(archive, change):
    ws = archive("mismatch")
    path = ws.path / "sta/feature/sta.step.json"
    raw = json.loads(path.read_text())
    sta = raw["sta"]
    settings = ws.snapshot["workspaceSpec"]["parameters"]
    lib = settings["sta.liberty"]
    if change == "other_temperature":
        sta["loaded_corners"][0] = "cold_10/rc1"
    elif change == "other_rc":
        sta["loaded_corners"][1] = "hot_100/rc1"
    elif change == "duplicate":
        sta["loaded_corners"][1] = sta["loaded_corners"][0]
    elif change == "wrong_summary":
        sta["signoff_metrics"]["corners"] = [
            {"sta_corner": "hot_100/rc2"},
            {"sta_corner": "cold_m10/rc2"},
        ]
    elif change == "no_library":
        lib[0]["rc_corner"] = "other"
    elif change == "ambiguous":
        lib.append(dict(lib[0]))
    elif change == "unspecified_temperature":
        lib[0].pop("temperature")
    elif change == "missing_count":
        sta["signoff_metrics"]["coverage"]["missing_count"] = 1
    else:
        settings["sta.signoff"].append({"invalid": True})
    path.write_text(json.dumps(raw))
    context = fingerprint(ws)
    assert "corners" in context["incomplete"]
    assert context["unqualified"]["sta_setup_wns"] == "corners_incomplete"
    assert context["unqualified"]["sta_hold_wns"] == "corners_incomplete"
    assert "die_area" not in context["unqualified"]
