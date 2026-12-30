import gzip
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from scripts.regression import database


def test_shared_gaps_do_not_mask_a_regression():
    before = {"gates": {"drv": False, "emir": False, "lec": True}, "metrics": {"drc_count": 1}}
    after = {"gates": {"drv": False, "emir": True, "lec": False}, "metrics": {"drc_count": 2}}
    assert database.compare(before, after) == {
        "status": "regression",
        "lost": ["lec"],
        "increased_violations": ["drc_count"],
        "changes": {"drc_count": 1},
        "missing_metrics": [],
        "degraded": [],
        "shared": ["drv"],
        "gained": ["emir"],
        "idb": before,
        "eccdb": after,
    }
    assert database.compare(before, before)["status"] == "unresolved"


def test_no_evidence_never_passes(tmp_path):
    with pytest.raises(ValueError, match="gate"):
        database.compare({"gates": {}}, {"gates": {}})
    assert database.pair(tmp_path, tmp_path, Path("a"), Path("b"))["status"] == "incomparable"


def test_project_fingerprint_tracks_contents_and_rejects_external_sources(tmp_path):
    bench = tmp_path / "bench"
    (bench / "home").mkdir(parents=True)
    for file in ("params.toml", "cli-param-overrides.json"):
        (bench / "home" / file).touch()
    (tmp_path / "project.json").write_text(
        json.dumps({"base_design": {"rtl_list": ["rtl/filelist.f"], "sdc": "clock.sdc"}})
    )
    (tmp_path / "clock.sdc").touch()
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    (rtl / "filelist.f").write_text("design.v\n")
    (rtl / "design.v").write_text("module a; endmodule")
    first = database.inputs(bench)
    (rtl / "design.v").write_text("module b; endmodule")
    assert first != database.inputs(bench)
    (rtl / "filelist.f").write_text("../clock.sdc")
    with pytest.raises(ValueError, match="unsupported"):
        database.inputs(bench)


def test_lec_checks_netlist_hashes(tmp_path):
    steps = {key: {"directory": key} for key in ("post_route_lec", "synthesis", "filler")}
    record = {"status": "proven"}
    for key in steps:
        (tmp_path / key / "output").mkdir(parents=True)
    for kind, stage in (("golden", "synthesis"), ("gate", "filler")):
        path = tmp_path / stage / "output/design.v"
        path.write_text("module test; endmodule")
        record[kind + "_verilog"] = str(path)
        record[kind + "_sha256"] = database.digest(path)
    (tmp_path / "post_route_lec/output/lec_result.json").write_text(json.dumps(record))
    assert database.lec(tmp_path, steps) == "proven"
    (tmp_path / "filler/output/design.v").write_text("changed")
    assert database.lec(tmp_path, steps) == "stale"


@pytest.mark.parametrize("problem", ["stale", "provisional", "missing", "mismatch", None])
def test_required_physical_gates(tmp_path, monkeypatch, problem):
    rows: list[dict] = [
        {"profile": "physical_signoff", "workspace": str(tmp_path), "status": "pass"}
    ]
    rows.extend(
        {"gate": key, "required": True, "status": "pass", "stale": False, "provisional": False}
        for key in database.PHYSICAL
    )
    if problem == "missing":
        rows.pop()
    elif problem in ("stale", "provisional"):
        rows[-1][problem] = True
    result = CompletedProcess([], 7 if problem == "mismatch" else 0, json.dumps(rows))
    monkeypatch.setattr(database.subprocess, "run", lambda *args, **kwargs: result)
    if problem:
        with pytest.raises(ValueError):
            database.signoff(Path("ecc"), tmp_path, "physical_signoff")
    else:
        assert database.signoff(Path("ecc"), tmp_path, "physical_signoff") == (
            "pass",
            {"physical_signoff." + key: True for key in database.PHYSICAL},
        )


def test_candidate_crash_fails_the_batch(tmp_path, monkeypatch, capsys):
    import sys

    def fixture(work, cli, *, native):
        if native:
            raise ValueError("missing candidate evidence")
        return {"gates": {"lec": True}}

    monkeypatch.setattr(database, "inputs", lambda work: "same")
    monkeypatch.setattr(database, "measure", fixture)
    monkeypatch.setattr(
        sys, "argv", ["check", "a", "b", str(tmp_path / "left"), str(tmp_path / "right"), "case"]
    )
    assert database.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "case": {
            "side": "eccdb",
            "status": "candidate_error",
            "reason": "missing candidate evidence",
        }
    }


@pytest.mark.parametrize("missing", ["step", "directory"])
def test_incomplete_emir_step_is_incomparable(tmp_path, monkeypatch, missing):
    stages = [*database.ZERO, "pre_floorplan", "synthesis", "post_route_lec", "harden"]
    steps = {k: {"name": k, "directory": k, "state": "Unstart"} for k in stages}
    if missing == "step":
        del steps["emir"]
        reason = "expected all required rtl2gds steps exactly once"
    else:
        del steps["emir"]["directory"]
        reason = "invalid step path"
    (tmp_path / "home").mkdir()
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": list(steps.values())}))
    monkeypatch.setattr(database, "inputs", lambda work: "same")
    assert database.pair(tmp_path, tmp_path / "next", Path("a"), Path("b")) == {
        "status": "incomparable",
        "side": "idb",
        "reason": reason,
    }


def test_missing_or_nonfinite_evidence_is_not_clean(tmp_path, monkeypatch):
    stages = [*database.ZERO, "pre_floorplan", "synthesis", "post_route_lec", "harden"]
    rows = [
        {"name": k, "directory": k, "state": "Success" if k == "drc" else "Unstart"} for k in stages
    ]
    (tmp_path / "home").mkdir()
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": rows}))
    analysis = tmp_path / "drc/analysis"
    analysis.mkdir(parents=True)
    (tmp_path / "drc/output").mkdir()
    (tmp_path / "drc/output/design.edb").write_bytes(b"ECCDB")
    (analysis / "qor_metrics.json").write_text('{"metrics":[{"id":"drc_count","value":NaN}]}')
    monkeypatch.setattr(database, "signoff", lambda *args: ("unknown", {}))
    sample = database.measure(tmp_path, Path("ecc"), native=True)
    assert sample["metrics"] == {}
    assert {k for k, ok in sample["gates"].items() if ok} == {"step.drc"}


def test_late_step_cannot_switch_backend(tmp_path):
    steps = {"routing": {"directory": "routing", "state": "Success"}}
    out = tmp_path / "routing/output"
    out.mkdir(parents=True)
    (out / "design.edb").write_bytes(b"ECCDB")
    (out / "geometry").mkdir()
    with pytest.raises(ValueError, match="unexpected backend in routing"):
        database.physical_outputs(tmp_path, steps, {}, native=True)


def test_signed_layout_and_duplicate_extraction(tmp_path):
    steps = {n: {"directory": n, "state": "Success"} for n in ("harden", "rcx")}
    for name in steps:
        (tmp_path / name / "output").mkdir(parents=True)
        (tmp_path / name / "output/geometry").mkdir()
    layout = tmp_path / "harden/output/a.gds"
    layout.write_bytes(b"layout")
    layout.with_suffix(".merge.json").write_text(
        json.dumps(
            {
                "gds_sha256": database.digest(layout),
                "status": "complete",
                "missing_count": 0,
            }
        )
    )
    (tmp_path / "rcx/rsp.json").write_text(
        json.dumps({"outputs": {"parasitics": [str(tmp_path / "rcx/output/a.spef")] * 9}})
    )
    result = database.physical_outputs(tmp_path, steps, {}, native=False)
    assert result["gds_digest"] and not result["spef_outputs"]
    layout.write_bytes(b"changed")
    assert not database.physical_outputs(tmp_path, steps, {}, native=False)["gds_digest"]


def test_deterioration_with_shared_gaps():
    gaps = {"sta_hold_wns": False, "rtl2gds": False}
    result = database.compare(
        {"gates": gaps, "metrics": {"sta_hold_wns": -0.01, "instance_count": 10}},
        {"gates": gaps, "metrics": {"sta_hold_wns": -0.2}},
    )
    assert result["status"] == "regression"
    assert result["degraded"] == ["sta_hold_wns"]
    assert result["missing_metrics"] == ["instance_count"]


def test_native_spef_and_antenna_evidence(tmp_path):
    steps = {n: {"directory": n, "state": "Success"} for n in ("antenna_check", "rcx")}
    for name in steps:
        output = tmp_path / name / "output"
        output.mkdir(parents=True)
        (output / "design.edb").write_bytes(b"ECCDB")
    feature = tmp_path / "antenna_check/feature"
    feature.mkdir()
    counts = {f"unmodeled_max_{kind}_car_count": 0 for kind in ("area", "side_area", "cut")}
    (feature / "antenna_check.step.json").write_text(json.dumps({"antenna_check": counts}))
    files = [tmp_path / f"rcx/output/{i}.spef.gz" for i in range(9)]
    for f in files:
        f.write_bytes(gzip.compress(b"*SPEF"))
    (tmp_path / "rcx/rsp.json").write_text(
        json.dumps({"outputs": {"parasitics": list(map(str, files))}})
    )
    metrics = {}
    gates = database.physical_outputs(tmp_path, steps, metrics, native=True)
    assert gates["spef_outputs"] and gates["antenna_model"]
    assert metrics == counts
    files[-1].write_bytes(files[-1].read_bytes()[:-4])
    with pytest.raises(EOFError):
        database.physical_outputs(tmp_path, steps, {}, native=True)


def test_missed_antenna_rules_and_tns_change_with_shared_failures():
    common = {"sta_hold_tns": False, "antenna_model": False}
    report = database.compare(
        {"gates": common, "metrics": {"sta_hold_tns": -1, "unmodeled_max_cut_car_count": 1}},
        {"gates": common, "metrics": {"sta_hold_tns": -2, "unmodeled_max_cut_car_count": 2}},
    )
    assert report["status"] == "regression"
    assert report["degraded"] == ["sta_hold_tns"]
    assert report["increased_violations"] == ["unmodeled_max_cut_car_count"]


# Same analyzed and explicit watts can round in either direction in 100 * watts / watts.
BM64_WATTS = 0.0025020037390432446
YSYX_WATTS = 0.00047361222632525974


def write_pg_feature(directory, watts, percent, **override):
    supply = {
        "total_explicit_supply_power_w": watts,
        "power_side_analyzed_w": watts,
        "incomplete_supply_power_w": 0.0,
        "coverage_percent": percent,
        **override,
    }
    feature = directory / "feature/emir.step.json"
    feature.parent.mkdir()
    feature.write_text(json.dumps({"emir": {"supply_coverage": supply}}))


@pytest.mark.parametrize(
    "percent, watts, expected",
    [
        (100.0, None, True),
        (99.99999999999999, YSYX_WATTS, True),
        (100.00000000000001, BM64_WATTS, True),
        (100.00000000000001, YSYX_WATTS, False),
        (99.99999999999999, None, False),
        (100.00000000000001, None, False),
        (99.99999, YSYX_WATTS, False),
        (99.99999999999997, YSYX_WATTS, False),
        (100.00000000000003, BM64_WATTS, False),
        (None, BM64_WATTS, False),
    ],
)
def test_pg_coverage_rounding_cannot_hide_unmapped_current(
    tmp_path, monkeypatch, percent, watts, expected
):
    stages = [*database.ZERO, "pre_floorplan", "synthesis", "post_route_lec", "harden"]
    rows = [
        {"name": k, "directory": f"{i}_{k}", "state": "Success" if k == "emir" else "Unstart"}
        for i, k in enumerate(stages)
    ]
    directory = tmp_path / rows[stages.index("emir")]["directory"]
    (tmp_path / "home").mkdir()
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": rows}))
    analysis = directory / "analysis"
    analysis.mkdir(parents=True)
    (directory / "output/geometry").mkdir(parents=True)
    if watts is not None:
        write_pg_feature(directory, watts, percent)
    (analysis / "qor_metrics.json").write_text(
        json.dumps(
            {
                "metrics": [
                    {"id": "emir_pg_coverage_percent", "value": percent},
                    {"id": "emir_em_coverage_percent", "value": percent},
                    {"id": "emir_pg_unmapped_ground_current_a", "value": 1e-12},
                ]
            }
        )
    )
    monkeypatch.setattr(database, "signoff", lambda *args: ("unknown", {}))
    sample = database.measure(tmp_path, Path("ecc"), native=False)
    assert sample["metrics"].get("emir_pg_coverage_percent") == percent
    gates = sample["gates"]
    assert gates["emir_pg_coverage_percent"] is expected
    assert gates["emir_em_coverage_percent"] is (percent in (100.0, 99.99999999999999))
    assert not gates["emir_pg_unmapped_ground_current_a"]


@pytest.mark.parametrize(
    "override",
    [
        {"power_side_analyzed_w": 0.002502003739043244},
        {"total_explicit_supply_power_w": 0.0, "power_side_analyzed_w": 0.0},
        {"total_explicit_supply_power_w": -BM64_WATTS, "power_side_analyzed_w": -BM64_WATTS},
        {"incomplete_supply_power_w": float("nan")},
        {"incomplete_supply_power_w": 1e-30},
        {"incomplete_supply_power_w": False},
        {"coverage_percent": 100.0},
    ],
)
def test_pg_rounding_requires_matching_feature_evidence(tmp_path, override):
    percent = 100.00000000000001
    write_pg_feature(tmp_path, BM64_WATTS, percent, **override)
    assert not database.full_pg_coverage(tmp_path, percent)


def test_missing_corners_cannot_be_hidden_by_positive_coverage(tmp_path, monkeypatch):
    stages = [*database.ZERO, "pre_floorplan", "synthesis", "post_route_lec", "harden"]
    rows = [
        {"name": k, "directory": k, "state": "Success" if k == "sta" else "Unstart"} for k in stages
    ]
    (tmp_path / "home").mkdir()
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": rows}))
    analysis = tmp_path / "sta/analysis"
    analysis.mkdir(parents=True)
    (tmp_path / "sta/output/geometry").mkdir(parents=True)
    monkeypatch.setattr(database, "signoff", lambda *args: ("unknown", {}))

    def run(available):
        (analysis / "qor_metrics.json").write_text(
            json.dumps({"metrics": [{"id": "sta_coverage_available_count", "value": available}]})
        )
        return database.measure(tmp_path, Path("ecc"), native=False)

    assert database.compare(run(13), run(1))["lost"] == ["sta_coverage_available_count"]
    assert database.compare(run(9), run(1))["degraded"] == ["sta_coverage_available_count"]
