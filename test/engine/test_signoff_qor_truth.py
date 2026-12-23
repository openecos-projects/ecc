"""Live checker evidence must agree across check, inspection and packaging."""

import json
import shutil
from unittest.mock import Mock

import pytest

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.data import StepEnum, ToolName
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step import StepDirectories
from chipcompiler.engine.signoff import SignoffPackageOptions, qor_truth
from chipcompiler.engine.signoff.collector import SignoffPackageCollector
from chipcompiler.engine.signoff.export import SignoffExportError, export_signoff_package_archive
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES
from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME, QOR_SUMMARY_FILENAME
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.tools.ecc.sta_qor import STA_QOR_SUMMARY_FILENAME
from test.engine.test_signoff_freshness import _check, _inspect
from test.engine.test_signoff_lineage import (
    _child_workspace,
    _init_project_with_parent,
    _make_bounded_late_stage_child,
)
from test.test_signoff_package import _make_engine_flow, _write_json

_MODES = ("setup", "hold")
_CORNER = "MAX_125/RCworst"


def _metrics(ws, name):
    return StepDirectories.of(ws).path(name) / "analysis" / QOR_METRICS_FILENAME


def _write_metrics(ws, name, **values):
    _write_json(
        _metrics(ws, name),
        {
            "schema_version": 3,
            "step": name,
            "tool": ToolName.ECC,
            "status": "success",
            "metrics": [
                {"id": key, "value": value, "unit": METRIC_REGISTRY[key][0]}
                for key, value in values.items()
            ],
        },
    )


def _sta_metrics(ws, setup=0, hold=0, **slack):
    _write_metrics(
        ws, "sta", sta_setup_violation_count=setup, sta_hold_violation_count=hold, **slack
    )


def _corner(ws, name=_CORNER):
    return StepDirectories.of(ws).path("sta") / "feature" / name / STA_QOR_SUMMARY_FILENAME


def _report(setup=0, hold=0):
    return {
        "path_groups": [],
        "summary": {
            "setup": {"nvp": setup, "wns": 0, "tns": 0, "frequency_mhz": 100},
            "hold": {"nvp": hold, "wns": 0, "tns": 0},
        },
    }


@pytest.fixture
def ws(tmp_path):
    _, root = _init_project_with_parent(tmp_path)
    workspace = _make_engine_flow(root).workspace
    _write_metrics(workspace, "lvs", lvs_count=0)
    _sta_metrics(workspace)
    # Save the actual gate records and leave them untouched while changing the live files.
    items = rebuild_home_checklist(workspace, persist=False)["checklist"]
    for name in ("sta", "drc", "lvs"):
        gates = [i for i in items if i["step"] == name and i["category"] == "quality_gate"]
        assert gates and all(i["state"] == "pass" for i in gates)
        _write_json(
            StepDirectories.of(workspace).path(name) / CHECKLIST_FILENAME,
            {"schema_version": 3, "kind": "signoff_checklist", "checklist": gates},
        )
    return workspace


def _blocked(ws, item_id):
    items = rebuild_home_checklist(ws, persist=False)["checklist"]
    (item,) = [i for i in items if i["id"] == item_id]
    assert (item["state"], item["policy"], item["blocked"]) == ("failed", "block", True)
    return item


def _reject_sta(ws, output, mode, reason, *fragments):
    item_id = f"quality.sta.{mode}_closed"
    item = _blocked(ws, item_id)
    for profile in ("rtl2gds", "physical_signoff"):
        status, gates = _check(ws.directory, profile)
        assert status == (6, "fail")
        assert gates["checklist_ready"]["status"] == "fail"
        gate = gates[f"sta_{mode}_clean"]
        assert (gate["status"], gate["reason"]) == ("fail", reason)
        assert "; ".join(gate["failed_items"]) == item["summary"]
    status, details = _inspect(ws)
    assert status == "blocked"
    assert item["summary"] in [detail["reason"] for detail in details]
    with pytest.raises(SignoffExportError) as error:
        export_signoff_package_archive(ws, str(output))
    assert item_id in str(error.value) and item["summary"] in str(error.value)
    assert all(text in item["summary"] for text in fragments)
    assert not output.exists()


@pytest.mark.parametrize("mode", _MODES)
def test_live_metrics_override_pass_and_recover(ws, tmp_path, mode):
    output = tmp_path / "release.tar.gz"
    _sta_metrics(ws, **{mode: 4})
    _reject_sta(
        ws, output, mode, "sta_violations", QOR_METRICS_FILENAME, f"sta_{mode}_violation_count=4"
    )
    _sta_metrics(ws)
    assert _check(ws.directory, "physical_signoff")[0] == (0, "pass")
    assert _inspect(ws)[0] != "blocked"
    export_signoff_package_archive(ws, str(output))
    assert output.is_file()


@pytest.mark.parametrize("mode", _MODES)
def test_corner_count_conflicts_identify_both_files_and_values(ws, tmp_path, mode):
    _write_json(_corner(ws), _report(**{mode: 3}))
    _reject_sta(
        ws,
        tmp_path / "blocked.tar.gz",
        mode,
        "sta_evidence_conflict",
        f"{_CORNER}/{STA_QOR_SUMMARY_FILENAME}",
        f"analysis/{QOR_METRICS_FILENAME}",
        f"sta_{mode}_violation_count=0",
        "corner_nvp=3",
    )


@pytest.mark.parametrize("damage", ["missing", "corrupt", "partial_setup", "not_exact", "mixed"])
def test_incomplete_matrix_never_falls_back_to_zero(ws, tmp_path, damage):
    path = _corner(ws)
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_text("{")
    elif damage == "partial_setup":
        report = _report()
        del report["summary"]["setup"]["tns"]
        _write_json(path, report)
    elif damage == "not_exact":
        _write_json(path, {**json.loads(path.read_bytes()), "extra": True})
    else:
        _second_corner(ws, _report())
    truth = qor_truth.evaluate_sta_timing_truth(ws)
    assert truth["setup"] == truth["hold"]
    _reject_sta(ws, tmp_path / "blocked.tar.gz", "setup", "sta_evidence_conflict", _CORNER)
    _blocked(ws, "quality.sta.hold_closed")


def _second_corner(ws, data):
    path = ws.config[StepEnum.STA.value]
    config = json.loads(path.read_bytes())
    config["signoff"][0]["MAX"].append("RCbest")
    _write_json(path, config)
    _write_json(_corner(ws, "MAX_125/RCbest"), data)


@pytest.mark.parametrize("damage", ["missing", "partial", "frequency"])
def test_setup_only_still_checks_setup_but_blocks_hold(ws, tmp_path, damage):
    report = _report()
    if damage == "missing":
        del report["summary"]["hold"]
    elif damage == "partial":
        del report["summary"]["hold"]["wns"]
    else:
        report["summary"]["setup"]["frequency_mhz"] = 0
    _write_json(_corner(ws), report)
    assert qor_truth.evaluate_sta_timing_truth(ws)["setup"].status == "pass"
    _reject_sta(ws, tmp_path / "blocked.tar.gz", "hold", "sta_evidence_conflict", _CORNER)
    report["summary"]["setup"]["nvp"] = 1
    _write_json(_corner(ws), report)
    assert qor_truth.evaluate_sta_timing_truth(ws)["setup"].reason == "sta_evidence_conflict"


def test_counts_sum_and_worst_slack_across_corners(ws):
    first, second = _report(setup=2), _report(setup=3)
    first["summary"]["setup"]["wns"] = -0.5
    second["summary"]["setup"]["tns"] = -4
    _write_json(_corner(ws), first)
    _second_corner(ws, second)
    _sta_metrics(ws, setup=5)
    truth = qor_truth.evaluate_sta_timing_truth(ws)
    assert (truth["setup"].reason, truth["hold"].status) == ("sta_violations", "pass")
    assert truth["setup"].failed_items[-1] == "setup corner_nvp=5, worst_wns=-0.5, worst_tns=-4"
    _sta_metrics(ws, setup=3)
    assert qor_truth.evaluate_sta_timing_truth(ws)["setup"].reason == "sta_evidence_conflict"


@pytest.mark.parametrize("source", ["corner", "metrics", "summary", "coverage", "checklist"])
def test_zero_nvp_cannot_override_timing_or_coverage_failure(ws, tmp_path, source):
    if source == "corner":
        report = _report()
        report["summary"]["setup"]["wns"] = -1
        _write_json(_corner(ws), report)
    elif source == "metrics":
        _sta_metrics(ws, sta_setup_tns=-2)
    elif source == "checklist":
        path = StepDirectories.of(ws).path("sta") / CHECKLIST_FILENAME
        cached = json.loads(path.read_bytes())
        cached["checklist"][0].update(state="failed", blocked=True, summary="coverage failed")
        _write_json(path, cached)
    else:
        path = _metrics(ws, "sta").with_name(QOR_SUMMARY_FILENAME)
        data = json.loads(path.read_bytes())
        gate = data["gates"][0]
        if source == "coverage":
            gate.update(state="unavailable", title="STA coverage failed")
        else:
            gate.update(state="failed", metrics=[{"id": "sta_setup_tns", "actual": -4}])
        _write_json(path, data)
    _reject_sta(ws, tmp_path / "blocked.tar.gz", "setup", "sta_violations")


@pytest.mark.parametrize("status", ["invalid", "missing_count", "partial", "oversized"])
def test_bad_metrics_override_both_cached_gates(ws, tmp_path, status):
    path = _metrics(ws, "sta")
    if status == "invalid":
        path.write_text("{")
    elif status == "missing_count":
        _write_metrics(ws, "sta")
    elif status == "partial":
        _write_metrics(ws, "sta", sta_setup_violation_count=0)
    else:
        path.write_bytes(b" " * (CHECKLIST_READ_MAX_BYTES + 1))
    for mode in _MODES:
        item = _blocked(ws, f"quality.sta.{mode}_closed")
        assert status in item["summary"]
    _reject_sta(ws, tmp_path / "blocked.tar.gz", "setup", "sta_evidence_unavailable", status)


def test_missing_metrics_only_uses_legacy_gate_when_no_real_corners(ws, tmp_path):
    for name in ("sta", "drc", "lvs"):
        _metrics(ws, name).unlink()
        (StepDirectories.of(ws).path(name) / CHECKLIST_FILENAME).unlink()
    _, gates = _check(ws.directory, "physical_signoff")
    for gate in ("sta_setup_clean", "sta_hold_clean", "drc_clean", "lvs_clean"):
        assert gates[gate]["status"] == "unknown"
    export_signoff_package_archive(ws, str(tmp_path / "legacy.tar.gz"))
    _write_json(_corner(ws), _report(hold=2))
    truth = qor_truth.evaluate_sta_timing_truth(ws)
    assert (truth["setup"].status, truth["hold"].reason) == ("pass", "sta_violations")
    _blocked(ws, "quality.sta.hold_closed")


def test_unconfigured_matrix_uses_metrics_and_check_reads_each_corner_once(ws, monkeypatch):
    _write_json(_corner(ws), _report())
    evaluate = Mock(wraps=qor_truth.evaluate_sta_timing_truth)
    read = Mock(wraps=qor_truth.json_read)
    monkeypatch.setattr(qor_truth, "evaluate_sta_timing_truth", evaluate)
    monkeypatch.setattr(qor_truth, "json_read", read)
    assert _check(ws.directory, "physical_signoff")[0] == (0, "pass")
    evaluate.assert_called_once()
    assert [call.args[0] for call in read.call_args_list].count(_corner(ws)) == 1
    _write_json(ws.config["sta"], {})
    _sta_metrics(ws, hold=1)
    assert evaluate(ws)["hold"].reason == "sta_violations"


@pytest.mark.parametrize(
    "damage",
    [
        "truncated",
        "non_object",
        "signoff",
        "liberty",
        "group",
        "unknown_corner",
        "rcx",
        "temperature",
    ],
)
def test_corrupt_sta_matrix_blocks_both_modes_and_packaging(ws, tmp_path, damage):
    path = ws.config["sta"]
    config = json.loads(path.read_bytes())
    if damage == "truncated":
        path.write_bytes(b'{"signoff":')
    elif damage == "non_object":
        path.write_text("[]")
    else:
        if damage in ("signoff", "liberty"):
            config[damage] = {}
        elif damage == "group":
            config["signoff"].append(None)
        elif damage == "unknown_corner":
            config["liberty"] = []
        elif damage == "rcx":
            config["signoff"][0]["MAX"].append(5)
        else:
            config["liberty"][0]["temperature"] = None
        _write_json(path, config)
    _reject_matrix(ws, tmp_path)


def _reject_matrix(ws, tmp_path):
    source = ws.config["sta"].relative_to(ws.directory).as_posix()
    for profile in ("physical_signoff", "rtl2gds"):
        status, gates = _check(ws.directory, profile)
        assert status == (6, "fail")
        for mode in _MODES:
            gate = gates[f"sta_{mode}_clean"]
            assert (gate["status"], gate["reason"], gate["source"]) == (
                "fail",
                "sta_evidence_conflict",
                source,
            )
    status, details = _inspect(ws)
    assert status == "blocked"
    assert any(d["location"] == source and d["policy"] == "block" for d in details)
    output = tmp_path / "blocked.tar.gz"
    with pytest.raises(SignoffExportError, match="config/sta_ecc.json"):
        export_signoff_package_archive(ws, str(output))
    assert not output.exists()
    result = SignoffPackageCollector(ws).collect(SignoffPackageOptions(materialize=False))
    assert any(issue.location == source and issue.required for issue in result.issues)
    assert source not in {entry["destination"] for entry in result.copied}


def test_rc_specific_liberty_and_default_cover_distinct_signoff_corners(ws, tmp_path):
    config = json.loads(ws.config["sta"].read_bytes())
    default = config["liberty"][0]
    config["liberty"].append({**default, "rc_corner": "Cbest", "path": ["best.lib"]})
    config["signoff"] = [{"MAX": ["Cbest", "RCworst"]}]
    _write_json(ws.config["sta"], config)
    dirs = StepDirectories.of(ws)
    for kind in ("report", "feature"):
        source = dirs.path("sta") / kind / _CORNER
        shutil.copytree(source, source.with_name("Cbest"))
    for corner in ("MAX_125/Cbest", _CORNER):
        _write_json(_corner(ws, corner), _report())
    (dirs.path("rcx") / "output/gcd_Cbest_125C.spef").write_bytes(b"Cbest")
    (dirs.path("harden") / "output/gcd_harden.png").write_bytes(b"image")
    _write_json(ws.directory / "home/qor_report.json", {"score": 90})
    for profile in ("rtl2gds", "physical_signoff"):
        assert _check(ws.directory, profile)[0] == (0, "pass")
    assert _inspect(ws)[0] != "blocked"
    output = tmp_path / "release.tar.gz"
    export_signoff_package_archive(ws, str(output))
    assert output.is_file()


@pytest.mark.parametrize(
    "overrides",
    [
        [{"rc_corner": "Cbest"}],
        [{"rc_corner": "RCworst"}, {"rc_corner": "RCworst"}],
        [{}, {"rc_corner": "Cbest", "temperature": -40}],
        [{"rc_corner": ""}],
        [{"path": []}],
        [{"path": [""]}],
        [{"min_path": "min.lib"}],
        [{"min_path": [""]}],
        [{"min_path": ["min.lib", "min.lib"]}],
        [{"min_path": ["max.lib"]}],
    ],
)
def test_invalid_liberty_mapping_blocks_all_signoff_consumers(ws, tmp_path, overrides):
    config = json.loads(ws.config["sta"].read_bytes())
    config["liberty"] = [{**config["liberty"][0], **fields} for fields in overrides]
    _write_json(ws.config["sta"], config)
    _reject_matrix(ws, tmp_path)


def test_legacy_absent_or_empty_sta_config_preserves_metric_evidence(ws, tmp_path):
    path = ws.config["sta"]
    path.unlink()
    assert _check(ws.directory, "physical_signoff")[0] == (0, "pass")
    _write_json(path, {})
    assert _check(ws.directory, "physical_signoff")[0] == (0, "pass")
    assert _inspect(ws)[0] != "blocked"
    export_signoff_package_archive(ws, str(tmp_path / "legacy.tar.gz"))


def test_harden_child_checks_ancestor_against_exported_matrix(ws, tmp_path):
    parent = ws.directory
    _write_json(_corner(ws), _report())
    child = _child_workspace(
        _make_bounded_late_stage_child(parent.parent, parent, "ws_harden", start="harden")
    )
    # Only the child still exports MAX_125/RCworst.
    _write_json(ws.config["sta"], {})
    status, gates = _check(child.directory, "physical_signoff")
    assert status == (0, "pass")
    assert gates["sta_hold_clean"]["source"].startswith(f"{parent.name}/")
    export_signoff_package_archive(child, str(tmp_path / "clean.tar.gz"))
    _write_json(_corner(ws), _report(hold=7))
    _reject_sta(
        child,
        tmp_path / "blocked.tar.gz",
        "hold",
        "sta_evidence_conflict",
        f"{parent.name}/{_corner(ws).relative_to(parent)}",
        "corner_nvp=7",
    )


@pytest.mark.parametrize("name", ["drc", "lvs"])
def test_zero_physical_count_cannot_override_failed_summary(ws, tmp_path, name):
    path = _metrics(ws, name).with_name(QOR_SUMMARY_FILENAME)
    summary = json.loads(path.read_bytes())
    gate_id = f"qor.{name}.clean"
    gate = next(gate for gate in summary["gates"] if gate["id"] == gate_id)
    gate["state"] = "failed"
    _write_json(path, summary)
    item = _blocked(ws, f"quality.{name}.clean")
    for profile in ("physical_signoff", "rtl2gds"):
        status, gates = _check(ws.directory, profile)
        assert status == (6, "fail")
        result = gates[f"{name}_clean"]
        assert (result["status"], result["reason"], result["violation_count"]) == (
            "fail",
            f"{name}_violations",
            0,
        )
        assert result["source"] == str(path.relative_to(ws.directory))
        assert result["failed_items"] == [item["summary"]]
    status, details = _inspect(ws)
    assert status == "blocked"
    assert item["summary"] in [detail["reason"] for detail in details]
    output = tmp_path / "blocked.tar.gz"
    with pytest.raises(SignoffExportError) as exc:
        export_signoff_package_archive(ws, str(output))
    assert item["summary"] in str(exc.value)
    assert not output.exists()


@pytest.mark.parametrize("name", ["drc", "lvs"])
@pytest.mark.parametrize("damage", ["violations", "corrupt", "missing_count", "oversized"])
def test_live_physical_checker_blocks_cached_pass(ws, tmp_path, name, damage):
    path = _metrics(ws, name)
    if damage == "violations":
        _write_metrics(ws, name, **{f"{name}_count": 6})
        assert _check(ws.directory, "physical_signoff")[0] == (6, "fail")
    elif damage == "corrupt":
        path.write_text("{")
    elif damage == "missing_count":
        _write_metrics(ws, name)
    else:
        path.write_bytes(b" " * (CHECKLIST_READ_MAX_BYTES + 1))
    item_id = f"quality.{name}.clean"
    item = _blocked(ws, item_id)
    assert str(path.relative_to(ws.directory)) in item["summary"]
    assert _inspect(ws)[0] == "blocked"
    with pytest.raises(SignoffExportError, match=item_id):
        export_signoff_package_archive(ws, str(tmp_path / "blocked.tar.gz"))
