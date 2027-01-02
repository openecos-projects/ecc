import gzip
import json
import os
from dataclasses import replace
from unittest.mock import Mock, call

import pytest

from chipcompiler.data.step import StepMetrics
from chipcompiler.data.workspace.layout import StepInput
from chipcompiler.tools.ecc import clock_tree
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc_placeopt import artifacts, metrics
from chipcompiler.tools.ecc_placeopt.telemetry import (
    PlaceOptStageTelemetry,
    parse_telemetry_file,
    validate_step_completion_gate,
)


@pytest.fixture
def parse(tmp_path):
    def read(payload):
        path = tmp_path / "telemetry.json"
        path.write_text(json.dumps(payload))
        return parse_telemetry_file(path)

    return read


@pytest.mark.parametrize(
    ("name", "rows"),
    [
        ("placement", [{"stage": "gp", "executed_gp": True}, {"stage": "legalize"}]),
        ("cts", [{"stage": "cts", "invoked_icts": True}, {"stage": "post_cts"}]),
        ("routing", [{"stage": "global_route"}, {"stage": "detailed_route"}]),
        ("macro_placement", [{"stage": "macro_placement"}]),
    ],
)
def test_gate_consumes_stage_evidence(parse, name, rows):
    rows[-1].update(legal=True, legal_violations=0)
    evidence = parse({"completed": True, "stages": rows})
    assert evidence.terminal_stage == rows[-1]["stage"]
    assert validate_step_completion_gate(name, evidence) == []


@pytest.mark.parametrize(
    ("name", "override", "expected"),
    [
        ("placement", {"executed_gp": False}, "Missing executed_gp"),
        ("placement", {"executed_gp": 1}, "Missing executed_gp"),
        ("placement", {"terminal_stage": "gp"}, "stop after legalize"),
        ("placement", {"legal_violations": 1}, "legal_violations"),
        ("placement", {"completed": False}, "completed is not true"),
        ("cts", {"invoked_icts": False}, "Missing invoked_icts"),
        ("cts", {"invoked_icts": None}, "Missing invoked_icts"),
        ("cts", {"legal": False}, "not legal"),
        ("cts", {"terminal_stage": "cts"}, "post_cts"),
        ("cts", {"legal_violations": False}, "legal_violations"),
        ("cts", {"failure_reason": "clock tree failed"}, "clock tree failed"),
    ],
)
def test_gate_rejects_insufficient_evidence(parse, name, override, expected):
    base = {
        "completed": True,
        "legal": True,
        "legal_violations": 0,
        "terminal_stage": "legalize" if name == "placement" else "post_cts",
        "executed_gp": True,
        "invoked_icts": True,
    }
    failures = validate_step_completion_gate(name, parse(base | override))
    assert len(failures) == 1 and expected in failures[0]


@pytest.mark.parametrize(
    "stage", ["detailed_route_handoff", "post_dr_spef_eco", "global_route", None]
)
def test_routing_requires_detailed_route_even_if_requested_stop_was_correct(parse, stage):
    payload = {"completed": True, "stopped_after": "detailed_route"}
    if stage is not None:
        payload["terminal_stage"] = stage
    failures = validate_step_completion_gate("routing", parse(payload))
    assert failures == [f"Expected detailed_route completion, got {stage or ''!r}"]


@pytest.mark.parametrize("stage", ["detailed_route_handoff", "post_dr_spef_eco"])
def test_routing_rejects_contradictory_last_stage(parse, stage):
    evidence = parse(
        {"completed": True, "terminal_stage": "detailed_route", "stages": [{"stage": stage}]}
    )
    assert validate_step_completion_gate("routing", evidence)


def test_no_clock_standalone_gp_still_requires_execution(parse):
    payload = {
        "completed": True,
        "mode": "placement",
        "executed": True,
        "terminal_stage": "placement",
        "legal": True,
        "legal_violations": 0,
    }
    evidence = parse(payload)
    assert validate_step_completion_gate("placement", evidence, no_clock=True) == []
    assert validate_step_completion_gate("placement", evidence)
    assert validate_step_completion_gate(
        "placement", parse(payload | {"executed": False}), no_clock=True
    ) == ["Missing executed_gp confirmation"]


@pytest.mark.parametrize(
    "payload",
    [
        {"stages": {}},
        {"stages": ["routing"]},
        {"rc_provenance": []},
    ],
)
def test_malformed_telemetry_is_rejected(parse, payload):
    with pytest.raises(ValueError, match="Invalid PlaceOpt"):
        parse(payload)


@pytest.mark.parametrize(
    "evidence",
    [
        {"rc_fallback": True},
        {"unauthorized_rc_fallback": True},
        {"rc_provenance": {"early": {"fallback_used": True, "fallback_authorized": False}}},
    ],
)
def test_rc_fallback_requires_authorization(parse, evidence):
    telemetry = parse({"completed": True, "terminal_stage": "detailed_route", **evidence})
    assert validate_step_completion_gate("routing", telemetry) == ["Unauthorized RC fallback"]


def test_pre_dr_timing_is_converted_and_kept_separate_from_signoff(
    workspace, make_step, monkeypatch
):
    step = make_step("routing")
    path = step.directory / "analysis/telemetry.json"
    row = {
        "stage": "detailed_route",
        "dr_mode": "fresh",
        "setup_wns_ps": -250,
        "hold_tns_ns": -1.25,
        "wall_ms": 13,
        "gr_overflow": 0,
        "setup_tns_ps": True,
    }
    path.write_text(json.dumps({"stages": [row]}))
    assert parse_telemetry_file(path).stages == (
        PlaceOptStageTelemetry(
            stage="detailed_route",
            metrics_stage="pre_dr",
            setup_wns_ns=-0.25,
            hold_tns_ns=-1.25,
            gr_overflow=0.0,
            wall_ms=13.0,
        ),
    )
    baseline = StepMetrics(data={"setup_wns_ns": 0.02})
    monkeypatch.setattr(ecc_metrics, "build_step_metrics", Mock(return_value=baseline))
    result = metrics.build_step_metrics(workspace, step)
    assert result is not None
    assert result.data == {
        "setup_wns_ns": 0.02,
        "placeopt_pre_dr_setup_wns_ns": -0.25,
        "placeopt_pre_dr_hold_tns_ns": -1.25,
        "placeopt_gr_overflow": 0.0,
    }


@pytest.mark.parametrize(
    ("name", "stage"),
    [
        ("placement", {"stage": "legalize"}),
        ("cts", {"stage": "post_cts"}),
        ("routing", {"stage": "detailed_route", "dr_mode": "fresh"}),
    ],
)
def test_placeopt_metrics_persist_as_trends(workspace, make_step, name, stage):
    step = make_step(name)
    feature = step.directory / f"feature/{name}.step.json"
    existing = {"cts": {"buffer_num": 17}} if name == "cts" else {}
    if existing:
        feature.write_text(json.dumps(existing))
    row = {
        **stage,
        "setup_wns_ps": -250,
        "setup_tns_ns": -2.5,
        "hold_wns_ps": -125,
        "hold_tns_ns": -1.25,
        "gr_overflow": 0,
    }
    analysis = step.directory / "analysis"
    (analysis / "telemetry.json").write_text(json.dumps({"stages": [row]}))

    assert metrics.build_step_metrics(workspace, step) is not None

    prefix = "placeopt_pre_dr_" if name == "routing" else "placeopt_"
    label = "PlaceOpt Pre-DR" if name == "routing" else "PlaceOpt"
    expected = {
        f"{prefix}setup_wns_ns": (-0.25, f"{label} Setup WNS"),
        f"{prefix}setup_tns_ns": (-2.5, f"{label} Setup TNS"),
        f"{prefix}hold_wns_ns": (-0.125, f"{label} Hold WNS"),
        f"{prefix}hold_tns_ns": (-1.25, f"{label} Hold TNS"),
        "placeopt_gr_overflow": (0.0, "PlaceOpt GR Overflow"),
    }
    values = {key: value for key, (value, _) in expected.items()}
    assert json.loads(feature.read_text()) == {**existing, "placeopt": values}
    qor = json.loads((analysis / "qor_metrics.json").read_text())
    assert qor["integrity"] == {
        "status": "pass",
        "invalid_metric_source_ids": [],
        "invalid_detail_ids": [],
    }
    records = {record["id"]: record for record in qor["metrics"]}
    summary = json.loads((analysis / "qor_summary.json").read_text())
    assert summary["metric_count"] == len(records)
    assert all(
        metric["id"] not in expected for gate in summary["gates"] for metric in gate["metrics"]
    )
    if existing:
        values["cts_buffer_count"] = 17
    assert {key: record["value"] for key, record in records.items()} == values
    timing_scope = f"{name}_placeopt_pre_dr" if name == "routing" else f"{name}_placeopt"
    for metric_id, (value, display_name) in expected.items():
        overflow = metric_id == "placeopt_gr_overflow"
        assert records[metric_id] == {
            "id": metric_id,
            "display_name": display_name,
            "value": value,
            "scope": f"{name}_placeopt" if overflow else timing_scope,
            "unit": "count" if overflow else "ns",
            "category": "routability_physical" if overflow else "timing",
            "confidence": "medium",
            "corner": None,
            "analysis_group": "placeopt_optimization",
            "rating": {"gate": False, "score": False, "trend": True},
            "project_role": "trend",
            "step_role": "secondary",
            "direction": "trend_only",
            "source": {
                "kind": "feature",
                "path": f"feature/{name}.step.json",
                "selector": f"/placeopt/{metric_id}",
            },
        }


@pytest.mark.parametrize("name", ["trial A", "trial_A", "trial_a"])
def test_placeopt_scopes_preserve_custom_step_names(workspace, make_step, monkeypatch, name):
    step = make_step(name)
    monkeypatch.setattr(ecc_metrics, "build_step_metrics", Mock(return_value=StepMetrics(data={})))
    analysis = step.directory / "analysis"
    row = {"stage": "detailed_route", "dr_mode": "fresh", "setup_wns_ps": -250, "gr_overflow": 0}
    (analysis / "telemetry.json").write_text(json.dumps({"stages": [row]}))

    assert metrics.build_step_metrics(workspace, step) is not None

    qor = json.loads((analysis / "qor_metrics.json").read_text())
    assert {record["id"]: record["scope"] for record in qor["metrics"]} == {
        "placeopt_gr_overflow": f"{name}_placeopt",
        "placeopt_pre_dr_setup_wns_ns": f"{name}_placeopt_pre_dr",
    }


@pytest.mark.parametrize(
    ("source_suffix", "dest_suffix"), [("", ""), ("", ".gz"), (".gz", ""), (".gz", ".gz")]
)
def test_publication_isolates_checkpoint_and_existing_links(tmp_path, source_suffix, dest_suffix):
    sources, outputs = [], []
    for suffix in (".def", ".v"):
        src = tmp_path / f"seed{suffix}{source_suffix}"
        dst = tmp_path / f"out{suffix}{dest_suffix}"
        content = suffix.encode()
        src.write_bytes(gzip.compress(content, mtime=0) if source_suffix else content)
        os.link(src, dst)
        sources.append(src)
        outputs.append(dst)
    assert artifacts.materialize_isolated_outputs(*sources, *outputs) == tuple(outputs)
    for src, dst in zip(sources, outputs, strict=True):
        assert src.stat().st_nlink == dst.stat().st_nlink == 1
        assert not src.samefile(dst)
        plain = gzip.decompress(dst.read_bytes()) if dest_suffix else dst.read_bytes()
        assert plain == (gzip.decompress(src.read_bytes()) if source_suffix else src.read_bytes())


@pytest.mark.parametrize(
    ("problem", "exception"),
    [("missing", FileNotFoundError), ("empty", ValueError), ("symlink", ValueError)],
)
def test_bad_second_source_preserves_previous_pair(tmp_path, problem, exception):
    first, second = tmp_path / "raw.def", tmp_path / "raw.v"
    first.write_bytes(b"new")
    if problem == "empty":
        second.touch()
    if problem == "symlink":
        second.symlink_to(first)
    dest = tmp_path / "published"
    dest.mkdir()
    outputs = (dest / "old.def", dest / "old.v")
    for path in outputs:
        path.write_bytes(b"old")
    with pytest.raises(exception):
        artifacts.materialize_isolated_outputs(first, second, *outputs)
    assert {p: p.read_bytes() for p in dest.iterdir()} == {p: b"old" for p in outputs}


def test_verify_rejects_shared_inode(tmp_path):
    output = tmp_path / "out.def"
    output.write_bytes(b"def")
    os.link(output, tmp_path / "other.def")
    assert output.stat().st_nlink == 2
    with pytest.raises(ValueError, match="shared inode"):
        artifacts.verify_unlinked_output_file(output)


def test_publication_reloads_only_new_files_before_placement_map(workspace, step, db_engine):
    old = Mock(spec=["close"])
    history = Mock()
    assert isinstance(ecc_runner.create_db_engine, Mock)
    assert isinstance(ecc_runner.save_data, Mock)
    history.attach_mock(old, "old")
    history.attach_mock(ecc_runner.create_db_engine, "reload")
    history.attach_mock(ecc_runner.save_data, "save")
    history.attach_mock(db_engine, "fresh")
    assert artifacts.reload_and_publish_step_artifacts(workspace, step, old)
    loaded = replace(step, input=StepInput(def_=step.output.def_, verilog=step.output.verilog))
    assert history.mock_calls == [
        call.old.close(),
        call.reload(workspace, loaded),
        call.save(
            workspace=workspace,
            step=step,
            ecc_module=db_engine,
            feature_step=False,
            clock_tree_graph=None,
            native_tree=None,
        ),
        call.fresh.feature_placement_map(json_path=step.feature.map),
        call.fresh.close(),
    ]


@pytest.mark.parametrize("mode,clock", [("off", True), ("lazy", False), ("eager", False)])
def test_disabled_cts_never_captures_graph(
    workspace, make_step, db_engine, monkeypatch, mode, clock
):
    workspace.parameters.data["geometry"] = {"mode": mode, "clock_tree": clock}
    step = make_step("cts")
    capture = Mock()
    monkeypatch.setattr(clock_tree, "capture_cts_clock_tree", capture)
    assert artifacts.reload_and_publish_step_artifacts(workspace, step, None)
    capture.assert_not_called()
    assert isinstance(ecc_runner.save_data, Mock)
    assert ecc_runner.save_data.call_args.kwargs["native_tree"] is None


@pytest.mark.parametrize("damage", ["missing", "empty", "symlink", "directory_link"])
def test_malformed_native_bundle_fails_before_publication(workspace, make_step, db_engine, damage):
    from chipcompiler.data.artifacts.geometry import CLOCK_TREE_FILENAMES

    workspace.parameters.data["geometry"] = {"mode": "lazy"}
    step = make_step("cts")
    directory = step.directory / "data/clock_tree"
    directory.mkdir(parents=True)
    for filename in CLOCK_TREE_FILENAMES.values():
        (directory / filename).write_bytes(b"native")
    last = directory / CLOCK_TREE_FILENAMES["clock_tree_strings"]
    if damage == "missing":
        last.unlink()
    elif damage == "empty":
        last.write_bytes(b"")
    elif damage == "symlink":
        last.symlink_to(last.rename(directory / "other"))
    else:
        directory.symlink_to(directory.rename(directory.with_name("other")))
    with pytest.raises(ValueError, match="clock tree"):
        artifacts.reload_and_publish_step_artifacts(workspace, step, None, clock_tree_dir=directory)
    assert isinstance(ecc_runner.save_data, Mock)
    ecc_runner.save_data.assert_not_called()
    db_engine.close.assert_called_once()


def test_cts_saves_clock_graph_and_closes_engine_on_failure(
    workspace, make_step, db_engine, monkeypatch
):
    step = make_step("cts")
    capture = Mock(return_value={"clock": "clk"})
    monkeypatch.setattr(clock_tree, "capture_cts_clock_tree", capture)
    assert isinstance(ecc_runner.save_data, Mock)
    ecc_runner.save_data.return_value = False
    assert not artifacts.reload_and_publish_step_artifacts(workspace, step, None)
    capture.assert_called_once_with(workspace, db_engine)
    assert ecc_runner.save_data.call_args.kwargs["clock_tree_graph"] == capture.return_value
    db_engine.close.assert_called_once_with()
