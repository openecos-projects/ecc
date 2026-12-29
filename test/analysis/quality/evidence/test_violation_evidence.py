import gzip
import json

import pytest

from chipcompiler.analysis.quality.evidence import analyze_evidence, details, geometry


def _drc(total):
    return {
        "drc": {"number": total},
        "detail_artifact": "feature/drc_violations.json.gz",
    }


def _lvs(total):
    return {
        "violation_count": total,
        "violation_summary": {"short": total},
        "violations_truncated": True,
        "violations": [{"type": "short", "nets": ["u/n", "v"], "bbox": [4, 3, 6, 4]}],
        "detail_artifact": "feature/lvs_detail.json.gz",
    }


def _shape(left, layer="M"):
    return {"type": "space", "shape": [left, 1, left + 2, 3, layer], "net": ["v", "u/n"]}


def test_exact_groups_regions_and_related_markers_are_distinct(evidence_workspace):
    markers = [_shape(0), _shape(4), _shape(2), _shape(100), _shape(100), _shape(0, "N")]
    shorts = [
        {"type": "short", "nets": ["u/n", "v"], "bbox": [4, 3, 6, 4]},
        {"type": "short", "nets": ["u/n", "other"], "bbox": [0, 1, 15, 2]},
    ]
    ws = evidence_workspace(
        {"drc": _drc(6), "lvs": _lvs(2)},
        details={"drc": markers, "lvs": {"violation_count": 2, "violations": shorts}},
        layouts={name: {"design_dbu": 2000} for name in ("drc", "lvs")},
    )
    before = {f: f.read_bytes() for f in ws.path.rglob("*") if f.is_file()}
    result = analyze_evidence(ws)["physical"]
    drc = result["drc"]
    assert drc["groups"] == [
        {"rule": "space", "layer": "M", "count": 5, "relatedCount": 2},
        {"rule": "space", "layer": "N", "count": 1, "relatedCount": 0},
    ]
    assert drc["regions"] == [
        {"rule": "space", "layer": "M", "count": 3, "bbox": [0, 1, 6, 3]},
        {"rule": "space", "layer": "M", "count": 2, "bbox": [100, 1, 102, 3]},
        {"rule": "space", "layer": "N", "count": 1, "bbox": [0, 1, 2, 3]},
    ]
    assert drc["samples"][0] == {
        "rule": "space",
        "layer": "M",
        "nets": ["u/n", "v"],
        "bbox": [4, 1, 6, 3],
        "relatedCount": 1,
    }
    assert result["lvs"]["groups"] == [
        {"rule": "short", "layer": None, "count": 2, "relatedCount": 1}
    ]
    assert result["lvs"]["samples"][0]["relatedCount"] == 2
    assert not ws.issues
    assert ws.unchanged()
    assert {f: f.read_bytes() for f in ws.path.rglob("*") if f.is_file()} == before


def test_lvs_preview_is_never_a_total_even_in_stage_cache(evidence_workspace):
    lvs = _lvs(7812)
    lvs["connectivity"] = [
        {"connectivity": "power", "short": {"count": 11}, "open": {"count": 0}, "total": 52}
    ]
    ws = evidence_workspace(
        {"lvs": lvs},
        metrics={"lvs": [{"id": "lvs_count", "value": 1, "unit": "count"}]},
    )
    result = analyze_evidence(ws)
    summary = result["physical"]["lvs"]
    assert (summary["total"], summary["inspected"], summary["detail"]) == (7812, 1, "preview")
    assert summary["groups"] == [
        {"rule": "short", "layer": None, "count": 7812, "relatedCount": None}
    ]
    assert summary["truncated"]
    assert result["physical"]["connectivity"] == [
        {"scope": "power", "open": 0, "short": 11, "total": 52}
    ]
    assert result["stages"] == [{"step": "lvs", "tool": "ecc", "metrics": {}}]
    assert "metric_source_conflict" in {issue["code"] for issue in ws.issues}


@pytest.mark.parametrize(
    "data",
    [
        {"violations": [], "violations_truncated": True},
        {"violations": [{"type": "open"}], "violations_complete": False},
        {"violation_count": False, "violations": []},
        {"violation_count": -1},
        {"violation_count": 1 << 60},
    ],
)
def test_unverified_lvs_total_stays_unknown(evidence_workspace, data):
    ws = evidence_workspace({"lvs": data})
    assert analyze_evidence(ws)["physical"]["lvs"]["total"] is None


def test_invalid_coordinates_and_unknown_scale_cannot_create_links(evidence_workspace):
    d = _shape(4)
    bad = {"type": "space", "shape": [2, False, 8, 9, "M"], "net": ["/tmp/secret", "v"]}
    ws = evidence_workspace(
        {"drc": _drc(2), "lvs": _lvs(1)},
        details={"drc": [d, bad], "lvs": {"violations": _lvs(1)["violations"]}},
        layouts={"drc": {"design_dbu": 1250}, "lvs": {"design_dbu": 2500}},
    )
    report = analyze_evidence(ws)
    assert "secret" not in json.dumps(report)
    assert report["physical"]["drc"]["groups"][0]["relatedCount"] is None
    assert report["physical"]["drc"]["samples"][0]["relatedCount"] is None
    assert report["physical"]["drc"]["samples"][1] == {
        "rule": "space",
        "layer": "M",
        "nets": [],
        "bbox": None,
        "relatedCount": None,
    }


def test_inconsistent_detail_is_explicit_even_if_summary_is_zero(evidence_workspace):
    ws = evidence_workspace({"drc": _drc(0)}, details={"drc": [_shape(1)]})
    drc = analyze_evidence(ws)["physical"]["drc"]
    assert (drc["total"], drc["detail"]) == (0, "conflict")
    assert "violation_count_conflict" in {issue["code"] for issue in ws.issues}


@pytest.mark.parametrize("kind", ["outside", "symlink", "compressed", "corrupt"])
def test_blocked_details_preserve_declared_counts(evidence_workspace, kind, monkeypatch):
    feature = _drc(1)
    if kind == "outside":
        feature["detail_artifact"] = "../external.json"
    ws = evidence_workspace({"drc": feature})
    target = ws.path / "drc/feature/drc_violations.json.gz"
    if kind == "symlink":
        path = ws.path / "external.json"
        path.write_text(json.dumps([_shape(8)]))
        target.symlink_to(path)
    elif kind == "compressed":
        monkeypatch.setattr(details, "_MAX_INFLATED", 4096)
        target.write_bytes(gzip.compress(json.dumps([_shape(2)]).encode() + b" " * 4096))
    elif kind == "corrupt":
        target.write_bytes(b"not gzip")
    result = analyze_evidence(ws)["physical"]["drc"]
    assert (result["total"], result["detail"], result["inspected"]) == (1, "summary", 0)
    assert "detail_unavailable" in {issue["code"] for issue in ws.issues}


def test_full_totals_survive_response_and_compute_limits(evidence_workspace, monkeypatch):
    markers = [_shape(i) for i in range(128)]
    ws = evidence_workspace(
        {"drc": _drc(len(markers)), "lvs": _lvs(1)},
        details={"drc": markers, "lvs": {"violations": _lvs(1)["violations"]}},
        layouts={name: {"design_dbu": 500} for name in ("drc", "lvs")},
    )
    monkeypatch.setattr(geometry, "_MAX_INTERSECTION_TESTS", 5)
    report = analyze_evidence(ws)["physical"]["drc"]
    assert report["total"] == report["inspected"] == len(markers)
    assert report["truncated"] and len(report["samples"]) < len(markers)
    assert report["regions"] == []
    assert report["groups"][0]["relatedCount"] is None
    assert {"region_limit", "intersection_limit"} <= {issue["code"] for issue in ws.issues}
