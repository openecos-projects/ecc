"""Check placement/final registration including reversed, non-uniform cells."""

import json
import struct

import pytest

from chipcompiler.analysis.quality.evidence import analyze_evidence
from chipcompiler.data.artifacts.geometry import HEADER


def _display(kind: str) -> bytes:
    document = {
        "kind": "map",
        "key": "egr_congestion_map:place_egr_union_overflow",
        "rows": 2,
        "columns": 2,
        "coordinate_unit": "um" if kind == "unit" else "dbu",
    }
    meta = json.dumps(document).encode()
    if kind == "json":
        meta = b"{"
    cells: list[tuple[int, int, int, int, int, int, float]] = [
        (1, 0, 0, 0, 4, 7, 0),
        (0, 0, 0, 7, 4, 20, 3),
        (0, 1, 4, 7, 10, 20, 0),
        (1, 1, 4, 0, 10, 7, 2),
    ]
    if kind == "duplicate":
        cells[0] = cells[2]
    if kind == "gap":
        cells[0] = (1, 0, 0, 0, 3, 7, 0)
    if kind == "out_of_range":
        cells[0] = (3, 0, 0, 0, 4, 7, 0)
    if kind == "nonfinite":
        cells[0] = (1, 0, 0, 0, 4, 7, float("nan"))
    header = HEADER.pack(b"ECOSDSP1", 1, 1, len(meta), 32, len(cells), 0)
    data = header + meta + b"".join(struct.pack("<IIiiiid", *cell) for cell in cells)
    return data[:-1] if kind == "short" else data


def _make(evidence_workspace, kind="complete"):
    rows = [
        {"type": "spacing", "shape": [1, 10, 3, 14, "wire"]},  # upper left
        {"type": "spacing", "shape": [3, 3, 5, 5, "wire"]},  # x == boundary, lower right
        {"type": "spacing", "shape": [4, 8, 6, 12, "wire"]},  # upper right
        {"type": "spacing", "shape": [10, 6, 12, 8, "wire"]},  # outside
    ]
    ws = evidence_workspace(
        {
            "placement": {},
            "drc": {"drc": {"number": len(rows)}, "detail_artifact": "feature/drc_violations.json"},
        },
        details={"drc": rows},
        layouts={
            "placement": {"design_dbu": 1},
            "drc": {
                "design_dbu": 2 if kind == "dbu" else 1,
                "die_bounding_width": 15 if kind == "width" else 10,
            },
        },
        metrics={
            "placement": [
                {
                    "id": "place_congestion_egr_overflow_total",
                    "value": 10 if kind == "total" else 5,
                    "unit": "count",
                },
                {
                    "id": "place_congestion_egr_overflow_max",
                    "value": 4 if kind == "peak" else 3,
                    "unit": "count",
                },
            ]
        },
    )
    folder = ws.path / "placement/feature/egr_congestion_map"
    folder.mkdir()
    (folder / "place_egr_union_overflow.gdisplay").write_bytes(_display(kind))
    return ws


def test_registered_egr_values_use_marker_centers_and_recorded_dbu(evidence_workspace):
    ws = _make(evidence_workspace)
    drc = analyze_evidence(ws)["physical"]["drc"]
    assert drc["placement"] == {"mapped": 3, "overflow": 2, "cells": 4, "overflowCells": 2}
    assert [row["placementOverflow"] for row in drc["samples"]] == [3, 2, 0, None]
    assert "marker_location_partial" in {issue["code"] for issue in ws.issues}


@pytest.mark.parametrize(
    "kind",
    [
        "width",
        "dbu",
        "total",
        "peak",
        "json",
        "unit",
        "short",
        "out_of_range",
        "nonfinite",
        "duplicate",
        "gap",
    ],
)
def test_unregistered_cells_do_not_supply_fake_zeros(evidence_workspace, kind):
    ws = _make(evidence_workspace, kind)
    drc = analyze_evidence(ws)["physical"]["drc"]
    assert drc["inspected"] == drc["total"] == 4
    assert "placement" not in drc
    assert all("placementOverflow" not in row for row in drc["samples"])
    assert {"egr_map_unavailable", "layout_frame_mismatch"} & {i["code"] for i in ws.issues}
