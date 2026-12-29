"""Process, model and estimated power identity are bound to the actual launch."""

import json
from copy import deepcopy

import pytest

from chipcompiler.analysis.quality.comparison import fingerprint
from chipcompiler.analysis.quality.comparison.provenance import digest, match_context


def _production_shape(ws):
    spec = ws.snapshot["workspaceSpec"]
    spec["pdk"].pop("commit")
    raw = spec["parameters"]["sta.liberty"]
    receipts = [
        {
            "corner": row["corner"],
            "temperature": row["temperature"],
            "paths_sha256": digest([row["corner"] + ".lib"]),
            "sha256": row.pop("sha256"),
        }
        for row in raw
    ]
    ws.started.update(
        build_commit=ws.flow["build_commit"],
        tools={"route_engine": "2" * 64, "ecc": "4" * 64},
        tool_identity_schema=1,
        process_identity={
            "schema_version": 1,
            "pdk_sha256": "6" * 64,
            "pdk_marker_sha256": "7" * 64,
            "libraries": receipts,
        },
    )
    return ws.started["process_identity"]


def _sample(ws):
    return {"fingerprint": fingerprint(ws)}


def test_new_workspace_release_and_models_are_portable_but_content_bound(archive):
    old, moved = archive("old"), archive("moved")
    _production_shape(old)
    receipt = _production_shape(moved)
    first = _sample(old)
    assert match_context(first, _sample(moved)) == ("verified", [])
    assert old.unchanged() and moved.unchanged()
    receipt["libraries"][1]["sha256"][0] = "5" * 64
    assert match_context(first, _sample(moved)) == ("incompatible", ["models_changed"])
    receipt["pdk_sha256"] = "8" * 64
    assert match_context(first, _sample(moved)) == (
        "incompatible",
        ["models_changed", "pdk_changed"],
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda doc: doc.update(schema_version=True),
        lambda doc: doc.pop("pdk_sha256"),
        lambda doc: doc.update(pdk_marker_sha256="../VERSION"),
        lambda doc: doc["libraries"].reverse(),
        lambda doc: doc["libraries"].pop(),
        lambda doc: doc["libraries"][1].update(sha256=["?"]),
        lambda doc: doc["libraries"][1].update(sha256=["1" * 64, "2" * 64]),
        lambda doc: doc["libraries"][0].update(paths_sha256="a" * 64),
        lambda doc: doc["libraries"][0].update(temperature=True),
        lambda doc: doc["libraries"][0].update(temperature=23),
    ],
)
def test_malformed_receipt_never_completes_partial_context(archive, change):
    ws = archive("ws")
    proof = _production_shape(ws)
    change(proof)
    fp = fingerprint(ws)
    assert {"models", "pdk"} <= set(fp["incomplete"])
    assert match_context({"fingerprint": fp}, {"fingerprint": fp})[0] != "verified"


def test_launch_model_hash_cannot_override_a_conflicting_saved_model(archive):
    ws = archive("ws")
    _production_shape(ws)
    library = ws.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0]
    library["sha256"] = ["1" * 64]
    assert "models" in fingerprint(ws)["incomplete"]


def test_model_receipt_does_not_obscure_a_different_loaded_library(archive):
    ws = archive("ws")
    _production_shape(ws)
    library = ws.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0]
    library["path"][0] += ".replacement"
    assert "models" in fingerprint(ws)["incomplete"]


def test_additional_min_library_needs_its_own_evidence(archive):
    ws = archive("ws")
    _production_shape(ws)
    ws.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0]["min_path"] = ["other.lib"]
    assert "models" in fingerprint(ws)["incomplete"]


def test_incomplete_coverage_is_distinct_from_a_different_process_or_workload(archive):
    before, after = archive("before"), archive("after")
    for ws in (before, after):
        _estimated(ws)
    after.started.pop("process_identity")
    a = {"fingerprint": fingerprint(before, effective_parameters={"db.vcd_path": ""})}
    b = _sample(after)
    assert match_context(a, b) == (
        "observational",
        ["activity_incomplete", "models_incomplete", "pdk_incomplete"],
    )
    after.snapshot["workspaceSpec"]["parameters"]["sta.liberty"][0]["path"][0] += ".new"
    assert match_context(a, _sample(after))[1][0] == "models_changed"


def _estimated(ws):
    _production_shape(ws)
    path = ws.path / "power_analysis/feature/power_analysis.step.json"
    power = json.loads(path.read_text())
    power.pop("vcd_sha256")
    power.update(vcd_used=None, run={"state": "Success"}, constraints={"sdc": {"sha256": "c" * 64}})
    path.write_text(json.dumps(power))


def test_vectorless_context_requires_explicit_no_waveform_and_the_same_analyzer(archive):
    ws = archive("noTrace")
    _estimated(ws)
    params = {"db.vcd_path": ""}
    original = fingerprint(ws, effective_parameters=params)
    assert "activity" not in original["incomplete"]
    assert "activity" in fingerprint(ws)["incomplete"]
    assert "activity" in fingerprint(ws, effective_parameters={"db.vcd_path": "file"})["incomplete"]
    ws.started["tools"]["ecc"] = "a" * 64
    second = fingerprint(ws, effective_parameters=params)
    assert second["axes"]["activity"] != original["axes"]["activity"]
    ws.started["tool_identity_schema"] = 0
    assert "activity" in fingerprint(ws, effective_parameters=params)["incomplete"]


def test_success_receipts_do_not_cross_another_generation(archive):
    ws = archive("notMatched")
    _production_shape(ws)
    before = deepcopy(ws.started)
    assert "pdk" not in fingerprint(ws)["incomplete"]
    ws.steps[0]["active_generation_id"] = "different"
    assert ws.started == before
    assert {"tools", "models", "pdk"} <= set(fingerprint(ws)["incomplete"])
