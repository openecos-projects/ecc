"""Only replayable, measured single-input changes can become tuning candidates."""

import json

import pytest

from chipcompiler.analysis.quality.findings import relate
from chipcompiler.analysis.quality.parameters import inspect_parameters
from chipcompiler.data.workspace.paths import workspace_config_paths


def test_checker_uses_the_existing_read_and_stays_out_of_reports(parameter_workspace, monkeypatch):
    ws = parameter_workspace()
    snapshot, detail = inspect_parameters(ws)
    check = snapshot.checker
    assert check is not None
    before = json.dumps(detail, allow_nan=False)
    assert "checker" not in before and "checker" not in repr(snapshot)

    def no_more_io(*args, **kwargs):
        pytest.fail("a suggestion must not trigger another workspace read")

    with monkeypatch.context() as guard:
        guard.setattr(ws, "read_bytes", no_more_io)
        guard.setattr(ws, "digest", no_more_io)
        assert check("timing_opt.hold_margin", 0.16)
        assert check("floorplan.core_util", 0.53)
        assert check("synthesis.strategy", "AREA 1")
        assert not check("flow.run_analysis", not snapshot.values["flow.run_analysis"])
        assert check("cts.max_fanout", 47.0)
        assert check("cts.skew_bound", "0.05")
        assert not check("route.RT.-thread_number", "7")
        assert not check("route.RT.-output_inter_result", "1")
    assert json.dumps(detail, allow_nan=False) == before
    assert ws.unchanged()


@pytest.mark.parametrize(
    ("key", "target"),
    [
        ("unknown", 5),
        ("../unsafe", 12),
        ("floorplan.core_util", 0.48),
        ("floorplan.core_util", 1.6),
        ("floorplan.core_util", True),
        ("floorplan.core_util", "0.55"),
        ("timing_opt.hold_margin", None),
        ("timing_opt.hold_margin", -0.01),
        ("timing_opt.hold_margin", float("nan")),
        ("timing_opt.hold_margin", float("inf")),
        ("timing_opt.hold_margin", 10**400),
        ("synthesis.strategy", "UNLISTED"),
        ("synthesis.strategy", "AREA 1\nfoo=1"),
        ("flow.run_analysis", 0),
        ("qor.profile", "low_power"),
        ("design.frequency_mhz", 150.0),
        ("pdk.libs", "lib"),
        ("floorplan.core_margin", [2, 4]),
        ("floorplan.core_margin", "[2,4]"),
        ("timing_opt.global_routing_rc", {"k": 1}),
        ("db.vcd_path", "/private/token.vcd"),
        ("db.vcd_path", "secret"),
        ("route.RT.-thread_number", "NaN"),
        ("route.RT.-thread_number", "050"),
        ("placement:place.target_density", 0.58),
    ],
)
def test_candidate_is_a_safe_typed_change_not_just_an_editable_field(
    parameter_workspace, key, target
):
    ws = parameter_workspace()
    snapshot, _ = inspect_parameters(ws)
    assert snapshot.checker is not None
    assert not snapshot.checker(key, target)


def test_summary_or_no_candidates_do_not_run_placement_profiles(parameter_workspace):
    def forbidden(*_):
        pytest.fail("no placement candidate was requested")

    ws = parameter_workspace(placement_resolver=forbidden)
    summary, _ = inspect_parameters(ws, details=False)
    assert summary.checker is None
    full, _ = inspect_parameters(ws)
    assert full == summary
    assert full.checker is not None
    assert not full.checker("placement:place.target_density", 0.52)
    assert not full.checker("placement:place.target_density", 2.0)
    assert full.checker("timing_opt.hold_margin", 0.14)


def test_explicit_preview_and_duplicate_candidates_share_profile_work(parameter_workspace):
    evaluated = []

    def resolve(base, data, pdk):
        value = data["step_params"]["placement"]["place.target_density"]
        evaluated.append(value)
        if value == 0.65:
            raise ValueError("invalid combined profile")
        if value == 0.67:
            return {}
        return {"target_density": 0.52 if value == 0.66 else value}

    ws = parameter_workspace(placement_resolver=resolve)
    key = "placement:place.target_density"
    snapshot, _ = inspect_parameters(ws, [f"{key}=0.63"])
    check = snapshot.checker
    assert check is not None
    for _ in range(2):
        assert check(key, 0.63)
        assert check(key, 0.64)
        assert not check(key, 0.65)
        assert not check(key, 0.66)
        assert not check(key, 0.67)
    assert evaluated == [0.63, 0.64, 0.65, 0.66, 0.67]
    assert ws.unchanged()


@pytest.mark.parametrize("cause", ["adjusted", "not_run", "missing", "drift", "conflict"])
def test_unconfirmed_or_drifted_settings_are_not_candidates(parameter_workspace, cause):
    ws = parameter_workspace()
    key = "timing_opt.hold_margin"
    for name in ("cts", "routing"):
        evidence = ws.path / f"custom_{name}/params.json"
        if cause == "adjusted":
            record = json.loads(evidence.read_text())
            record["config"]["optimization"]["hold_stage.hold_margin"] = 0.05
            evidence.write_text(json.dumps(record))
        elif cause == "not_run":
            ws.step(name)["state"] = "Unstart"
        elif cause == "missing":
            evidence.unlink()
    if cause == "drift":
        path = ws.path / "home/params.toml"
        path.write_text(path.read_text().replace("utilitization = 0.48", "utilitization = 0.45"))
        key = "floorplan.core_util"
    if cause == "conflict":
        path = workspace_config_paths(ws.path)["optimization"]
        path.write_text(json.dumps({"hold_stage": {"hold_margin": 0.09}}))
        manifest = {"files": {path.name: {"sha256": "outdated"}}}
        (ws.path / "home/config-derived-manifest.json").write_text(json.dumps(manifest))
    snapshot, _ = inspect_parameters(ws)
    assert snapshot.checker is not None
    assert not snapshot.checker(key, 0.19)


@pytest.mark.parametrize("key", ["route.RT.-enable_timing", "route.RT.-output_csv"])
def test_unsupported_option_remains_visible_but_is_excluded_from_tuning(parameter_workspace, key):
    ws = parameter_workspace(explicit={key: "1"})
    snapshot, report = inspect_parameters(ws, ["floorplan.core_util=0.52", f"{key}=0"])
    row = next(r for r in report["records"] if r["key"] == key)
    assert row["current"] == row["resolved"] == row["config"] == snapshot.values[key] == "1"
    assert row["firstAffected"] == "routing"
    assert row["support"]["native"] == "unsupported"
    assert row["support"]["consumption"] == "unknown"
    assert row["support"]["improved"] is None
    assert not row["support"]["recommendable"]
    assert snapshot.checker is not None and not snapshot.checker(key, "0")
    preview = report["preview"]
    assert not preview["valid"] and not preview["changes"] and not preview["invalidated"]
    assert preview["errors"] == [{"key": key, "code": "unsupported_native_parameter"}]
    assert ws.unchanged()


def test_diagnostics_link_only_eligible_controls_without_dropping_evidence(parameter_workspace):
    _, detail = inspect_parameters(parameter_workspace())
    records = {row["key"]: row for row in detail["records"]}
    blocked = records["route.bottom_layer"]
    blocked["support"]["recommendable"] = False
    before = json.dumps(detail)
    issues = [{"action": "inspect_geometry", "code": "gate"}]
    relate(issues, {"paths": []}, detail)
    assert "route.bottom_layer" not in issues[0]["relatedKeys"]
    assert "route.top_layer" in issues[0]["relatedKeys"]
    assert json.dumps(detail) == before


@pytest.mark.parametrize("outline", ["mode", "dimensions", "ambiguous", "override"])
def test_fixed_or_uncertain_outline_disallows_automatic_resizing(parameter_workspace, outline):
    mode = "floorplan.die_builder.mode"
    ws = parameter_workspace(explicit={mode: "die_size"} if outline == "mode" else {})
    state = ws.snapshot
    if outline == "dimensions":
        state["parameters"] = {"die": {"size": [600.0, 660.0]}}
    if outline == "ambiguous":
        state["parameters"] = {"die": {"size": [600.0]}}
    if outline == "override":
        state["parameters"] = {
            "config_overrides": {"floorplan": {"die_builder": {"mode": "die_size"}}}
        }
    snapshot, report = inspect_parameters(ws, ["floorplan.core_util=0.52"])
    assert report["preview"]["valid"]  # Manual edits are still handled by the normal CLI.
    records = {row["key"]: row for row in report["records"]}
    assert snapshot.checker is not None
    for name, target in (
        (mode, "die_util"),
        ("floorplan.die_builder.die_size.width_micron", 333),
        ("floorplan.die_builder.die_size.height_micron", 333),
        ("floorplan.core_util", 0.52),
        ("floorplan.aspect_ratio", 0.95),
    ):
        assert not records[name]["support"]["recommendable"], name
        assert not snapshot.checker(name, target)
    assert snapshot.checker("timing_opt.hold_margin", 0.16)
    assert ws.unchanged()
