import gzip
import hashlib
import json
import os
from types import SimpleNamespace

from chipcompiler.data import EccOutput, EccStep
from chipcompiler.replay.analysis import collect_analysis


def test_drc_results_freeze_native_positions_and_do_not_reuse_old_report(tmp_path):
    step = SimpleNamespace(name="drc", directory=tmp_path / "drc_ecc")
    report = step.directory / "data/drc/violation_map.json"
    report.parent.mkdir(parents=True)
    row = {"type": "cut_spacing", "shape": [1, 2, 3, 4, "M2"], "original_layer": "V1", "net": ["n"]}
    report.write_text(json.dumps([row]))
    attempt = tmp_path / "attempt"
    result = collect_analysis(step, attempt, 0)
    payload = json.loads((attempt / result["analysis"]).read_text())
    view = payload["views"][0]
    assert view["items"] == [
        {
            "label": "cut_spacing",
            "details": {"original_layer": "V1"},
            "bboxes": [[1, 2, 3, 4]],
            "nets": ["n"],
        }
    ]
    report.write_text("[]")
    assert json.loads((attempt / result["analysis"]).read_text())["views"][0] == view
    assert view["source"]["report"] == "data/drc/violation_map.json"
    assert not (attempt / "subflows/analysis/overlays/sources").exists()
    os.utime(report, ns=(1, 1))
    result = collect_analysis(step, tmp_path / "new", 2)
    assert result["analysis_view_count"] == 0
    assert json.loads((tmp_path / "new" / result["analysis"]).read_text())["unavailable"]


def test_timing_retains_corner_slack_and_pin_path_without_guessing_geometry(tmp_path):
    step = SimpleNamespace(name="sta", directory=tmp_path / "sta_ecc")
    report = step.directory / "feature/slow/rc/timing_paths.json"
    report.parent.mkdir(parents=True)
    report.write_text(
        json.dumps(
            {
                "corner": "slow",
                "paths": [
                    {
                        "analysis_type": "setup",
                        "slack_ns": -0.2,
                        "start_point": "a/Q",
                        "end_point": "b/D",
                        "stages": [
                            {"instance": "a", "pin": "a/Q"},
                            {"instance": "b", "pin": "b/D"},
                        ],
                    }
                ],
            }
        )
    )
    result = collect_analysis(step, tmp_path / "attempt", 0)
    view = json.loads((tmp_path / "attempt" / result["analysis"]).read_text())["views"][0]
    assert view["label"] == "slow · setup"
    assert view["items"][0]["details"]["stages"] == [
        {"instance": "a", "pin": "a/Q"},
        {"instance": "b", "pin": "b/D"},
    ]
    assert view["items"][0]["value"] == -0.2
    assert "bboxes" not in view["items"][0]


def test_placeopt_republishing_outputs_preserves_live_replay(tmp_path):
    from chipcompiler.tools.ecc_placeopt.artifacts import materialize_isolated_outputs

    output = tmp_path / "output"
    geometry = output / "geometry"
    capture = geometry / "replay/attempts/live/capture"
    capture.mkdir(parents=True)
    manifest = geometry / "replay/manifest.json"
    manifest.write_text('{"status":"recording"}')
    sources = (tmp_path / "new.def", tmp_path / "new.v")
    destinations = (output / "design.def", output / "design.v")
    for source, destination in zip(sources, destinations, strict=True):
        source.write_text(source.name)
        destination.write_text("stale")

    materialize_isolated_outputs(*sources, *destinations)

    assert [path.read_text() for path in destinations] == ["new.def", "new.v"]
    assert manifest.read_text() == '{"status":"recording"}'
    assert capture.is_dir()
    assert list(geometry.iterdir()) == [geometry / "replay"]


def test_power_components_keep_watts_and_reported_totals(tmp_path):
    from chipcompiler.replay.analysis import power
    from chipcompiler.tools.ecc.power_artifacts import POWER_DATASET_COLUMNS

    path = tmp_path / "power.tsv"
    header = "\t".join(POWER_DATASET_COLUMNS)
    path.write_text(
        f"# mode=average\n{header}\n"
        "0\t\t\ta\tVDD\tVSS\t1.2\t0.125\t0.125\t0.0625\n"
        "0\t\t\tb\tVDD\tVSS\t1.2\t0.25\t0.25\t0.125\n"
    )
    views = power(path)
    assert [(v["summary"]["component"], v["unit"]) for v in views] == [
        (component, "W") for component in ["total", "internal", "switching", "leakage"]
    ]
    assert [v["items"][0]["value"] for v in views] == [0.3125, 0.125, 0.125, 0.0625]
    assert all(v["summary"]["reported_sum_w"] == sum(i["value"] for i in v["items"]) for v in views)


def test_formal_witness_stays_logical_and_is_frozen_before_staging_cleanup(tmp_path):
    step = SimpleNamespace(name="lec", directory=tmp_path / "lec")
    directory = tmp_path / "attempt"
    capture = directory / "capture"
    capture.mkdir(parents=True)
    witness = {
        "bad_frame": 2,
        "output_mismatches": [{"signal": "y", "golden": True, "revised": False}],
    }
    event = capture / "kepler-worker-0.json"
    event.write_text(
        json.dumps(
            {"phase": "sec_counterexample", "state_domain": "analysis_state", "metrics": witness}
        )
    )
    result = collect_analysis(step, directory, 0)
    event.unlink()
    view = json.loads((directory / result["analysis"]).read_text())["views"][0]
    assert view["summary"]["coordinate_space"] == "logical"
    assert view["items"] == [
        {"label": key.replace("_", " "), "details": value} for key, value in witness.items()
    ]
    assert not any("instances" in item or "bboxes" in item for item in view["items"])


def test_power_geometry_is_preferred_frozen_and_stale_or_invalid_geometry_falls_back(tmp_path):
    from chipcompiler.tools.ecc.power_artifacts import POWER_DATASET_COLUMNS

    step = SimpleNamespace(name="power_analysis", directory=tmp_path / "powerAnalysis_ecc")
    raw = step.directory / "data/pw/power_reporter/power.tsv"
    spatial = step.directory / "output/geometry/power/instance_power_geometry.tsv"
    raw.parent.mkdir(parents=True)
    spatial.parent.mkdir(parents=True)
    header = "\t".join(POWER_DATASET_COLUMNS)
    raw.write_text(f"# mode=average\n{header}\n0\t\t\ta\tVDD\tVSS\t1.2\t0.125\t0.125\t0.0625\n")
    spatial.write_text("instance_name\tlx\tly\thx\thy\ttotal_power_w\na\t1\t2\t3\t4\t0.3125\n")
    metadata = {
        "schema": "ecos.power.geometry.v1",
        "matched_instances": 1,
        "unresolved_instances": 2,
    }
    spatial.with_name("metadata.json").write_text(json.dumps(metadata))
    attempt = tmp_path / "a"
    result = collect_analysis(step, attempt, 2)
    (view,) = json.loads((attempt / result["analysis"]).read_text())["views"]
    assert view["items"] == [{"instance_ref": 0, "value": 0.3125}]
    assert json.loads((attempt / result["analysis"]).read_text())["instances"] == ["a"]
    assert view["summary"]["spatial_coverage"] == metadata
    source = attempt / result["analysis"]
    frozen = source.read_text()
    os.utime(spatial, ns=(1, 1))
    result = collect_analysis(step, tmp_path / "b", 2)
    fallback = json.loads((tmp_path / "b" / result["analysis"]).read_text())["views"][0]
    assert fallback["summary"]["component"] == "total"
    assert fallback["items"] == [{"instance_ref": 0, "value": 0.3125}]
    spatial.write_text("instance_name\tlx\tly\thx\thy\ttotal_power_w\na\t3\t2\t1\t4\t0.3125\n")
    result = collect_analysis(step, tmp_path / "c", 2)
    fallback = json.loads((tmp_path / "c" / result["analysis"]).read_text())["views"][0]
    assert fallback["summary"]["component"] == "total"
    assert fallback["items"] == [{"instance_ref": 0, "value": 0.3125}]
    assert source.read_text() == frozen


def test_power_staging_precedes_legacy_then_compressed_dataset(tmp_path):
    from chipcompiler.replay.storage import read_json
    from chipcompiler.tools.ecc.power_artifacts import POWER_DATASET_COLUMNS

    step = SimpleNamespace(name="power_analysis", directory=tmp_path / "power")
    staged = step.directory / "data/pw/power_geometry/instance_power_geometry.tsv"
    legacy = step.directory / "output/geometry/power/instance_power_geometry.tsv"
    dataset = step.directory / "output/power.tsv.gz"
    for path in (staged, legacy):
        path.parent.mkdir(parents=True)
        path.write_text("instance_name\tlx\tly\thx\thy\ttotal_power_w\na\t1\t2\t3\t4\t0.5\n")
        path.with_name("metadata.json").write_text(json.dumps({"origin": path.parent.name}))
    header = "\t".join(POWER_DATASET_COLUMNS)
    dataset.write_bytes(
        gzip.compress(
            f"# mode=average\n{header}\n0\t\t\ta\tVDD\tVSS\t1.2\t0.1\t0.2\t0.3\n".encode()
        )
    )

    def first_view(name):
        attempt = tmp_path / name
        result = collect_analysis(step, attempt, 2)
        return read_json(attempt / result["analysis"])["views"][0]

    view = first_view("staged")
    assert view["source"] == {
        "report": staged.relative_to(step.directory).as_posix(),
        "sha256": hashlib.sha256(staged.read_bytes()).hexdigest(),
    }
    assert view["summary"]["spatial_coverage"] == {"origin": "power_geometry"}
    os.utime(staged, ns=(1, 1))
    assert first_view("legacy")["summary"]["spatial_coverage"] == {"origin": "power"}
    legacy.unlink()
    staged.write_text("instance_name\tlx\tly\thx\thy\ttotal_power_w\na\t3\t2\t1\t4\t0.5\n")
    fallback = first_view("fallback")
    assert fallback["source"]["report"] == "output/power.tsv.gz"
    assert fallback["summary"]["spatial_coverage"] == {}


def test_failed_emir_uses_only_fresh_display_through_workspace_alias(tmp_path):
    import struct

    from chipcompiler.replay.diagnostics import require_evidence
    from chipcompiler.replay.results import collect_results
    from chipcompiler.tools.geometry_display import HEADER

    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    step_dir = alias / "step"
    manifest = step_dir / "output/geometry/geometry.manifest"
    asset = manifest.parent / "display/0000.gdisplay"
    asset.parent.mkdir(parents=True)
    info = json.dumps(
        {"kind": "ir", "key": "ir:vdd", "label": "VDD", "dbu_per_micron": 1000}
    ).encode()
    body = struct.pack("<IIiiiid", 0, 0, 0, 0, 10, 10, 0.99)
    asset.write_bytes(HEADER.pack(b"ECOSDSP1", 1, 1, len(info), 32, 1, 0) + info + body)
    manifest.write_text(
        "schema_version=1\ndbu_per_micron=1000\ndisplay.0000=display/0000.gdisplay\n"
    )
    step = EccStep(
        name="emir",
        directory=step_dir,
        output=EccOutput(geometry_manifest=manifest),
    )
    attempt = alias / "attempt"
    stamp = manifest.stat().st_mtime_ns
    result = collect_results(step, attempt, stamp, alias)
    require_evidence(step.name, attempt, result)
    assert result["analysis_view_count"] == 1
    assert json.loads((attempt / result["analysis"]).read_text())["geometry_display"] is True
    assert collect_analysis(step, attempt, stamp + 1) == {}


def test_timing_keeps_finite_slack_and_sanitizes_optional_details(tmp_path):
    from types import SimpleNamespace

    from chipcompiler.replay.analysis import collect_analysis

    step = SimpleNamespace(name="sta", directory=tmp_path / "sta")
    report = step.directory / "feature/corner/timing_paths.json"
    report.parent.mkdir(parents=True)
    report.write_text(
        '{"paths":[{"slack_ns":-1.0,"arrival_ns":NaN,"required_ns":Infinity,'
        '"stages":[{"incremental_delay_ns":1e999}]}]}',
        encoding="utf-8",
    )
    invalid = report.parent.parent / report.name
    invalid.write_text('{"paths":[{"slack_ns":Infinity}]}', encoding="utf-8")
    destination = tmp_path / "attempt"

    result = collect_analysis(step, destination, 0)
    index = json.loads((destination / result["analysis"]).read_text())
    (view,) = index["views"]
    (item,) = view["items"]
    assert item["value"] == -1.0
    assert item["details"] == {
        "slack_ns": -1.0,
        "arrival_ns": None,
        "required_ns": None,
        "stages": [{"incremental_delay_ns": None}],
    }
    assert index["unavailable"] == ["feature/timing_paths.json: Non-finite analysis value"]


def test_harden_deliverables_isolate_escaping_paths(tmp_path):
    from types import SimpleNamespace

    from chipcompiler.replay.reports import deliverables

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "external.gds"
    external.touch()
    link = workspace / "linked.lib"
    link.symlink_to(external)
    valid = workspace / "valid.lef"
    valid.touch()
    step = SimpleNamespace(output=SimpleNamespace(gds=external, lib=link, lef=valid))
    unavailable = []

    result = deliverables(step, 0, workspace, unavailable)

    assert [item["label"] for item in result["items"]] == ["valid.lef"]
    assert len(unavailable) == 2


def test_antenna_uses_one_current_valid_detail_source(tmp_path):
    import gzip

    step = SimpleNamespace(name="antenna_check", directory=tmp_path / "step")
    archive = step.directory / "feature/antenna_violations.json.gz"
    legacy = step.directory / "data/mj/antenna_checker/antenna_violations.json"
    for path in (archive, legacy):
        path.parent.mkdir(parents=True)
    data = b'{"violations":[{"type":"antenna","ratio":1.5}]}'
    archive.write_bytes(gzip.compress(data))
    legacy.write_bytes(data)
    archive.with_name("antenna_check.step.json").write_text('{"antenna_check":{}}')
    for i, expected in enumerate((archive, legacy)):
        attempt = tmp_path / str(i)
        result = collect_analysis(step, attempt, 0)
        payload = json.loads((attempt / result["analysis"]).read_text())
        (view,) = payload["views"]
        assert view["source"]["report"] == expected.relative_to(step.directory).as_posix()
        archive.write_bytes(b"corrupt")
