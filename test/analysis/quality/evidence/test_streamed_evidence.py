"""Row-wise decoding keeps only compact marker data, even in large native reports."""

import gzip
import json
import math

import pytest

from chipcompiler.analysis.quality.evidence import analyze_evidence, details
from chipcompiler.analysis.quality.evidence.geometry import Marker, regions


@pytest.mark.parametrize("block", [1, 7, 127])
def test_lvs_document_split_in_utf8_and_numeric_tokens(monkeypatch, block):
    monkeypatch.setattr(details, "_CHUNK", block)
    native = {
        "connectivity": [],
        "value": 3.7e-17,
        "violation_count": 125,
        "violations": [
            {"type": "short", "net": "测试", "bbox": [-100, 17, 200, 300]},
            {"type": "open", "nets": ["层次/P", "N"]},
        ],
        "violations_truncated": True,
    }
    data = gzip.compress(json.dumps(native, ensure_ascii=False).encode())
    result = details.decode(data, compressed=True, drc=False, names={})
    assert result["violations"] == [
        Marker("short", None, (-100, 17, 200, 300), ("测试",)),
        Marker("open", None, None, ("N", "层次/P")),
    ]
    assert result["violation_count"] == 125
    assert result["violations_truncated"]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"violations":[],"violations":[]}',
        b'{"violations":[],"violation_count":1,}',
        b'{"violations":[{"type":"open"},]}',
        b'{"violations":[]}\n{"violations":[]}',
        b'{"violations":',
        b'{"bad":"\xff","violations":[]}',
        b'{"violations": []',
        b'{"other": 2}',
        b'{"violations":"[]"}',
    ],
)
def test_invalid_tail_or_duplicate_section_drops_all_rows(raw):
    assert details.decode(raw, compressed=False, drc=False, names={}) == {}


def test_record_and_row_limits_and_crc(monkeypatch):
    monkeypatch.setattr(details, "MAX_MARKERS", 1)
    monkeypatch.setattr(details, "_MAX_VALUE", 64)
    for raw in (
        b'[{"type":"a"},{"type":"b"}]',
        json.dumps([{"type": "x" * 128}]).encode(),
    ):
        assert details.decode(raw, compressed=False, drc=True, names={}) == {}
    bad_crc = gzip.compress(b"[]")[:-8] + bytes(8)
    assert details.decode(bad_crc, compressed=True, drc=True, names={}) == {}


def test_only_representational_roundoff_is_accepted_for_coverage(evidence_workspace):
    reported = math.nextafter(100.0, math.inf)
    invalid = math.nextafter(reported, math.inf)
    ws = evidence_workspace(
        {
            "emir": {
                "emir": {
                    "supply_coverage": {"coverage_percent": reported},
                    "em_summary": {"coverage_percent": invalid},
                }
            }
        },
        metrics={"emir": [{"id": "emir_pg_coverage_percent", "unit": "%", "value": reported}]},
    )
    evidence = analyze_evidence(ws)
    assert evidence["power"]["emir"]["supplyCoveragePercent"] == reported
    assert evidence["power"]["emir"]["emCoveragePercent"] is None
    assert evidence["stages"][0]["metrics"] == {"emir_pg_coverage_percent": reported}
    assert not ws.issues


def test_region_limit_preserves_the_largest_overlapping_component():
    isolated = [Marker("space", "M", (0, 2 * i, 1, 2 * i + 1), ()) for i in range(1000)]
    bridge = Marker("space", "M", (1, 299, 2, 305), ())
    extra = [Marker("cut", "N", (1, 3, 3, 4), ())] * 2
    assert regions([*isolated, bridge, *extra], limit=2) == [
        {"rule": "space", "layer": "M", "count": 5, "bbox": [0, 298, 2, 305]},
        {"rule": "cut", "layer": "N", "count": 2, "bbox": [1, 3, 3, 4]},
    ]
