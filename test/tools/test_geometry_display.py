"""Native display publication binds immutable, validated files to one snapshot."""

import json
import os
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.data import EccOutput, EccStep, Workspace
from chipcompiler.replay.artifacts import reference_geometry
from chipcompiler.tools.geometry_display import HEADER, begin, invalidate, metadata, publish


def asset(path, *, key="power:total", kind="power", dbu=1000, records=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    info = {"kind": kind, "key": key, "label": "Total power", "dbu_per_micron": dbu}
    data = json.dumps(info).encode()
    if records:
        # Independent MessagePack maps; publisher validates offsets, never decodes samples.
        body = b"\x80\x80" + struct.pack("<QQQ", 0, 1, 2)
        header = HEADER.pack(b"ECOSDSP1", 1, 2, len(data), 0, 2, 40 + len(data) + 2)
    else:
        body = struct.pack("<IIiiiid", 0, 0, -10, 20, 30, 40, 0.001)
        header = HEADER.pack(b"ECOSDSP1", 1, 1, len(data), 32, 1, 0)
    path.write_bytes(header + data + body)
    return info


def step_at(root):
    manifest = root / "output/geometry/geometry.manifest"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("schema_version=1\ndbu_per_micron=1000\n")
    return SimpleNamespace(
        name="power_analysis",
        directory=str(root),
        output=SimpleNamespace(geometry_manifest=str(manifest)),
    )


def published(step):
    manifest = Path(step.output.geometry_manifest)
    return [
        manifest.parent / line.split("=", 1)[1]
        for line in manifest.read_text().splitlines()
        if line.startswith("display.")
    ]


@pytest.mark.parametrize("failure", ["begin", "publish"])
@pytest.mark.parametrize("error", [OSError, RuntimeError])
def test_display_failure_does_not_fail_step_with_replay_off(tmp_path, monkeypatch, failure, error):
    from chipcompiler.tools import eda, geometry_display

    workspace = Workspace(directory=tmp_path)
    workspace.parameters.data["replay"] = {"enabled": False}
    manifest = Path(step_at(tmp_path).output.geometry_manifest)
    step = EccStep(
        name="power_analysis", directory=tmp_path, output=EccOutput(geometry_manifest=manifest)
    )
    monkeypatch.setattr(eda, "_run_step", lambda *_: True)

    def fail(*_, **_kwargs):
        raise error("display write failed")

    monkeypatch.setattr(geometry_display, failure, fail)
    assert eda.run_step(workspace, step) is True


def test_publication_is_immutable_and_replay_fingerprints_assets(tmp_path):
    step = step_at(tmp_path)
    source = tmp_path / "data/power.gdisplay"
    expected = asset(source)
    publish(step, 0)
    first = published(step)[0]
    original = first.read_bytes()
    assert metadata(first) == expected
    reference = reference_geometry(Path(step.output.geometry_manifest))["shared_geometry"]
    assert first.relative_to(first.parents[2]).as_posix() in reference["files"]
    invalidate(step)
    assert published(step) == [] and first.read_bytes() == original
    asset(source, key="power:leakage")
    publish(step, 0)
    assert published(step)[0] != first and not first.exists()


def test_stale_files_and_duplicate_copies_are_not_published(tmp_path):
    step = step_at(tmp_path)
    stale = tmp_path / "data/stale.gdisplay"
    asset(stale)
    os.utime(stale, ns=(1, 1))
    source = tmp_path / "data/current.gdisplay"
    asset(source, key="current")
    duplicate = tmp_path / "feature/current.gdisplay"
    duplicate.parent.mkdir()
    duplicate.write_bytes(source.read_bytes())
    publish(step, 2)
    assert [metadata(p)["key"] for p in published(step)] == ["current"]


def test_conflicts_and_units_fail_without_changing_manifest(tmp_path):
    step = step_at(tmp_path)
    source = tmp_path / "data/a.gdisplay"
    asset(source)
    publish(step, 0)
    manifest = Path(step.output.geometry_manifest)
    before = manifest.read_bytes()
    asset(tmp_path / "data/b.gdisplay", dbu=2000)
    with pytest.raises(ValueError, match="Duplicate"):
        publish(step, 0)
    assert manifest.read_bytes() == before
    asset(tmp_path / "data/b.gdisplay", key="different", dbu=2000)
    with pytest.raises(ValueError, match="unit mismatch"):
        publish(step, 0)
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("stale", [False, True])
def test_publish_skips_escaping_links_and_keeps_valid_assets(tmp_path, caplog, stale):
    step = step_at(tmp_path / "step")
    external = tmp_path / "outside.gdisplay"
    asset(external)
    target = Path(step.directory) / "data/escape.gdisplay"
    target.parent.mkdir()
    target.symlink_to(external)
    if stale:
        os.utime(target, ns=(1, 1), follow_symlinks=False)
    asset(target.parent / "valid.gdisplay", key="valid")
    assert publish(step, 2)
    assert [metadata(path)["key"] for path in published(step)] == ["valid"]
    assert ("Skipping geometry display candidate" in caplog.text) is not stale


@pytest.fixture(params=["eager", "headless"])
def display_step(tmp_path, request):
    step = step_at(tmp_path)
    if request.param == "headless":
        manifest = Path(step.output.geometry_manifest)
        manifest.unlink()
        (tmp_path / "output/chip.def").touch()
        (tmp_path / "output/geometry_sidecars/run").mkdir(parents=True)
        marker = {
            "schema_version": 2,
            "mode": "headless",
            "ready": True,
            "step": step.name,
            "def": "chip.def",
            "attempt_id": "run",
            "sidecars_dir": "geometry_sidecars/run",
        }
        manifest.with_name("headless.json").write_text(json.dumps(marker))
    return step


def display_target(step):
    if Path(step.output.geometry_manifest).exists():
        return published(step)[0]
    return Path(step.directory) / "output/geometry_sidecars/run/display/0000.gdisplay"


@pytest.mark.parametrize("encoding", ["records", "cells", "compressed", "too_small"])
def test_display_publication_bytes(display_step, tmp_path, encoding):
    source = tmp_path / "data/reporter.gdisplay"
    info = asset(source, records=encoding != "cells")
    original = source.read_bytes()
    magic, version, _, size, _, count, index = HEADER.unpack_from(original)
    start = HEADER.size + size
    catalog = original[HEADER.size : start]
    body = original[start:]
    if encoding == "compressed":
        header = HEADER.pack(magic, version, 3, size, 0, count, index - start)
        source.write_bytes(header + catalog + zlib.compress(body, level=9))
    elif encoding == "too_small":
        header = HEADER.pack(magic, version, 2, size, 0, 0, start)
        source.write_bytes(header + catalog + bytes(8))
    before = source.read_bytes()
    assert publish(display_step, 0)
    target = display_target(display_step)
    data = target.read_bytes()
    assert metadata(target, validate_index=True) == info
    assert source.read_bytes() == before
    if encoding == "records":
        assert len(data) < len(original)
        assert HEADER.unpack_from(data) == (magic, version, 3, size, 0, count, index - start)
        assert data[HEADER.size : start] == catalog
        assert zlib.decompress(data[start:]) == body
    else:
        assert data == before
    if encoding == "records" or not Path(display_step.output.geometry_manifest).exists():
        source.write_bytes(b"truncated reporter")
        assert target.read_bytes() == data


@pytest.mark.parametrize("failure", ["source", "write", "target"])
def test_transcode_failure_is_atomic(display_step, tmp_path, monkeypatch, failure):
    source = tmp_path / "data/reporter.gdisplay"
    asset(source, records=True)
    manifest = Path(display_step.output.geometry_manifest)
    binding = manifest if manifest.exists() else manifest.with_name("headless.json")
    before = binding.read_bytes()

    def write(target, data):
        if failure == "write":
            raise OSError("disk full")
        target.write_bytes(data[:-1])

    if failure == "source":
        source.write_bytes(source.read_bytes()[:-8] + bytes(8))
    monkeypatch.setattr("chipcompiler.tools.geometry_display.write_bytes_atomic", write)
    with pytest.raises(OSError if failure == "write" else ValueError):
        publish(display_step, 0)
    assert binding.read_bytes() == before
    assert not list((tmp_path / "output").rglob("*.gdisplay"))
    assert not (tmp_path / "output/geometry_sidecars/run/display").exists()


def test_records_validate_every_offset_and_truncation(tmp_path):
    path = tmp_path / "records.gdisplay"
    expected = asset(path, records=True)
    assert metadata(path, validate_index=True) == expected
    data = bytearray(path.read_bytes())
    struct.pack_into("<Q", data, len(data) - 16, 3)
    path.write_bytes(data)
    with pytest.raises(ValueError, match="offset"):
        metadata(path, validate_index=True)
    path.write_bytes(data[:-1])
    with pytest.raises(ValueError, match="size/index"):
        metadata(path, validate_index=True)


def test_compressed_catalog_is_lazy_and_checks_decoded_index(tmp_path):
    path = tmp_path / "compressed.gdisplay"
    info = asset(path, records=True)
    raw = path.read_bytes()
    magic, version, _, size, _, count, _ = HEADER.unpack_from(raw)
    catalog = raw[HEADER.size : HEADER.size + size]
    header = HEADER.pack(magic, version, 3, size, 0, count, 2) + catalog
    body = raw[HEADER.size + size :]
    path.write_bytes(header + zlib.compress(body, 1))
    assert metadata(path, validate_index=True) == info
    for invalid in (
        b"bad zlib",
        zlib.compress(body[:-1]),
        zlib.compress(body + b"x"),
        *(
            zlib.compress(b"xx" + struct.pack("<QQQ", *offsets))
            for offsets in [(1, 1, 2), (0, 0, 2), (0, 2, 1), (0, 1, 3)]
        ),
    ):
        path.write_bytes(header + invalid)
        assert metadata(path) == info
        with pytest.raises(ValueError):
            metadata(path, validate_index=True)
    length = 64 * 1024 * 1024 + 1
    path.write_bytes(
        HEADER.pack(magic, version, 3, size, 0, 1, length)
        + catalog
        + zlib.compress(bytes(length) + struct.pack("<QQ", 0, length), 1)
    )
    with pytest.raises(ValueError, match="offset"):
        metadata(path, validate_index=True)


def test_copy_failure_keeps_old_manifest_and_removes_partial_publication(tmp_path, monkeypatch):
    step = step_at(tmp_path)
    asset(tmp_path / "data/a.gdisplay")
    publish(step, 0)
    manifest = Path(step.output.geometry_manifest)
    before = manifest.read_bytes()
    directories = list((manifest.parent / "display").iterdir())

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr("chipcompiler.tools.geometry_display.link_or_copy_atomic", fail)
    with pytest.raises(OSError, match="disk full"):
        publish(step, 0)
    assert manifest.read_bytes() == before
    assert list((manifest.parent / "display").iterdir()) == directories


def test_replay_index_reuses_geometry_without_opening_large_text_report(tmp_path):
    from chipcompiler.replay.analysis import collect_analysis

    step = step_at(tmp_path)
    step.name = "power_analysis"
    asset(tmp_path / "data/power.gdisplay")
    publish(step, 0)
    text_report = tmp_path / "data/pw/power_reporter/power.tsv"
    text_report.parent.mkdir(parents=True)
    text_report.write_text("invalid legacy report: must not be decoded")
    attempt = tmp_path / "attempt"
    result = collect_analysis(step, attempt, 0)
    assert result == {
        "analysis": "subflows/analysis/overlays/index.json",
        "analysis_view_count": 1,
    }
    assert json.loads((attempt / result["analysis"]).read_text()) == {
        "schema": "ecos.replay.analysis.v2",
        "views": [],
        "unavailable": [],
        "geometry_display": True,
    }


def test_begin_uses_filesystem_clock_and_invalidates_drc_binding(tmp_path, monkeypatch):
    step = step_at(tmp_path)
    manifest = Path(step.output.geometry_manifest)
    manifest.write_text(manifest.read_text() + "drc=old.gdisplay\n")
    original = Path.touch

    def touch_with_server_clock(path, *args, **kwargs):
        original(path, *args, **kwargs)
        os.utime(path, ns=(123456, 123456))

    monkeypatch.setattr(Path, "touch", touch_with_server_clock)
    assert begin(step) == 123456
    assert "drc=" not in manifest.read_text()
    assert list((tmp_path / "data").iterdir()) == []


def test_helper_rcx_assets_are_not_published_or_replayed_as_filler_results(tmp_path):
    from chipcompiler.replay.analysis import collect_analysis

    step = step_at(tmp_path)
    source = tmp_path / "data/clock_tree/rcx/result.gdisplay"
    asset(source, key="rcx:typical", kind="rcx", records=True)
    step.name = "filler"
    publish(step, 0)
    assert published(step) == []
    assert collect_analysis(step, tmp_path / "attempt-filler", 0) == {}
    # The owning RCX stage still publishes and reuses exactly the same data.
    step.name = "RCX"
    publish(step, 0)
    assert [metadata(path)["kind"] for path in published(step)] == ["rcx"]
    assert collect_analysis(step, tmp_path / "attempt-rcx", 0) == {
        "analysis": "subflows/analysis/overlays/index.json",
        "analysis_view_count": 1,
    }
    # An already-bound auxiliary dataset must not leak into a new Replay index.
    step.name = "filler"
    assert collect_analysis(step, tmp_path / "attempt-existing", 0) == {}


@pytest.mark.parametrize("fresh", [True, False])
def test_failed_check_publishes_only_current_bound_geometry(tmp_path, monkeypatch, fresh):
    from chipcompiler.replay.diagnostics import require_evidence
    from chipcompiler.replay.results import collect_results
    from chipcompiler.tools import eda

    workspace = Workspace(directory=tmp_path)
    manifest = Path(step_at(tmp_path).output.geometry_manifest)
    step = EccStep(
        name="power_analysis", directory=tmp_path, output=EccOutput(geometry_manifest=manifest)
    )

    def fail(*_):
        asset(tmp_path / "data/current.gdisplay")
        if fresh:
            manifest.touch()
        else:
            os.utime(manifest, ns=(1, 1))
        return False

    monkeypatch.setattr(eda, "_run_step", fail)
    assert eda.run_step(workspace, step) is False
    attempt = tmp_path / "attempt"
    results = collect_results(step, attempt, 2, tmp_path)
    if fresh:
        require_evidence(step.name, attempt, results)
        assert results["diagnostic_only"] and published(step)
        results.pop("shared_geometry")
        with pytest.raises(ValueError, match="diagnostic"):
            require_evidence(step.name, attempt, results)
    else:
        assert not published(step)
        assert results["analysis_view_count"] == 0


def test_display_index_handles_invalid_asset_whitespace_and_stale_manifest(tmp_path):
    from chipcompiler.replay.analysis import collect_analysis

    step = step_at(tmp_path)
    manifest = Path(step.output.geometry_manifest)
    asset(manifest.parent / "good.gdisplay")
    manifest.write_text("schema_version=1\ndisplay.bad=missing\ndisplay.good= good.gdisplay  \n")
    stamp = manifest.stat().st_mtime_ns
    assert collect_analysis(step, tmp_path / "attempt", stamp)["analysis_view_count"] == 1
    assert collect_analysis(step, tmp_path / "attempt", stamp + 1)["analysis_view_count"] == 0
    asset(tmp_path / "data/current.gdisplay")
    with pytest.raises(ValueError, match="Missing dbu_per_micron in geometry manifest"):
        publish(step, 0)


def test_invalidate_holds_display_lock_and_cleans_up_failed_replace(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from chipcompiler.tools import geometry_display

    step = step_at(tmp_path)
    manifest = Path(step.output.geometry_manifest)
    content = "schema_version=1\ndisplay.0000=current.gdisplay\n"
    manifest.write_text(content, encoding="utf-8")
    held = False

    @contextmanager
    def lock(path):
        nonlocal held
        assert path == manifest.parent / "display"
        held = True
        try:
            yield
        finally:
            held = False

    def fail_replace(_from, to):
        assert held
        assert to == manifest
        raise OSError("rename failed")

    monkeypatch.setattr(geometry_display, "workspace_lock", lock)
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="rename failed"):
        invalidate(step)
    assert manifest.read_text(encoding="utf-8") == content
    assert list(manifest.parent.iterdir()) == [manifest]
    assert not held
