import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.cli.command_handlers import chipview
from chipcompiler.cli.core.inputs import ChipviewInput, OutputOptions, ProjectOptions
from chipcompiler.cli.core.types import CommandContext, OutputMode
from test.binary_v3 import bundle_directory
from test.flow_fixture import step_fields


def _context(workspace: Path) -> CommandContext:
    return CommandContext(
        project_dir=str(workspace.parent),
        project=str(workspace.parent),
        run_dir=str(workspace),
        run_id=workspace.name,
        output_mode=OutputMode.TEXT,
    )


def _manifest(geometry: Path) -> None:
    geometry.mkdir(parents=True, exist_ok=True)
    files = {
        "meta": "geometry.meta.bin",
        "shapes": "geometry.shapes.bin",
        "owners": "geometry.owners.bin",
        "payload": "geometry.payload.bin",
        "names": "geometry.names.bin",
        "name_index": "geometry.name_index.bin",
        "sidmap": "geometry.sidmap.bin",
        "view": "geometry.view.bin",
    }
    for name in files.values():
        (geometry / name).write_bytes(b"x")
    lines = ["schema_version=1", "shape_count=1", "owner_count=1", "payload_size=1"]
    lines.extend(f"{key}={value}" for key, value in files.items())
    (geometry / "geometry.manifest").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _workspace(tmp_path: Path, *, step: str = "routing") -> Path:
    workspace = tmp_path / "workspace"
    step_dir = workspace / f"{step}_ecc" / "output"
    _manifest(step_dir / "geometry")
    (workspace / "home").mkdir(parents=True)
    (workspace / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": step,
                        "tool": "ecc",
                        "state": "Success",
                        **step_fields(step, "ecc"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _input(step: str = "routing") -> ChipviewInput:
    return ChipviewInput(
        output=OutputOptions(),
        project=ProjectOptions(),
        step=step,
    )


def test_chipview_rejects_missing_display(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    viewer = tmp_path / "chip-viewer-native"
    viewer.write_text("#!/bin/sh\n", encoding="utf-8")
    viewer.chmod(0o755)
    monkeypatch.setenv("ECOS_CHIP_VIEWER_BIN", str(viewer))
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET"):
        monkeypatch.delenv(key, raising=False)

    result = chipview.chipview(_input(), _context(workspace))

    assert result.exit_code != 0
    assert result.records[0]["error"] == "chipview_display_unavailable"


def test_chipview_reports_missing_viewer(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("ECOS_CHIP_VIEWER_BIN", raising=False)
    monkeypatch.delenv("ECOS_ELECTRON_RESOURCES_PATH", raising=False)

    result = chipview.chipview(_input(), _context(workspace))

    assert result.exit_code != 0
    assert result.records[0]["error"] == "chipview_viewer_unavailable"
    assert "built-in terminal" in result.records[0]["reason"]


def test_chipview_reports_unknown_step(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    monkeypatch.setenv("DISPLAY", ":99")

    result = chipview.chipview(_input("cts"), _context(workspace))

    assert result.exit_code != 0
    assert result.records[0]["error"] == "chipview_step_not_found"
    assert "routing" in result.records[0]["available"]


def test_chipview_rejects_incomplete_geometry_manifest(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    manifest = workspace / "routing_ecc/output/geometry/geometry.manifest"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("geometry.view.bin", "missing.view.bin"),
        encoding="utf-8",
    )
    monkeypatch.setenv("DISPLAY", ":99")

    result = chipview.chipview(_input("routing"), _context(workspace))

    assert result.exit_code != 0
    assert result.records[0]["error"] == "chipview_geometry_invalid"
    assert "view" in result.records[0]["reason"]


def test_chipview_rejects_truncated_bundle(tmp_path):
    workspace = _workspace(tmp_path)
    bundle = workspace / "routing_ecc/output/design.edb"
    bundle.write_bytes(bundle_directory(0x000F)[:-1])

    result = chipview.chipview(_input(), _context(workspace))

    assert result.exit_code != 0
    record = result.records[0]
    assert (record["error"], record["manifest"]) == ("chipview_geometry_invalid", str(bundle))
    assert "TOC" in record["reason"]


# A directory or the step name selects the step.
@pytest.mark.parametrize(
    ("step", "selector", "binary"),
    [
        ("routing", "routing_ecc", False),
        ("routing", "routing", False),
        ("routing", "routing_ecc", True),
        ("routing", "routing", True),
        ("drc", "drc", True),
    ],
)
def test_chipview_launches_viewer_with_saved_geometry(
    tmp_path, monkeypatch, step, selector, binary
):
    workspace = _workspace(tmp_path, step=step)
    output = workspace / f"{step}_ecc" / "output"
    drc_data = output.parent / "feature" / "drc.step.json"
    if step == "drc":
        drc_data.parent.mkdir()
        drc_data.write_text('{"drc": {"number": 0, "distribution": {}}}')
    if binary:
        artifact = output / "design.edb"
        artifact.write_bytes(bundle_directory())
        flag = "--eccdb"
    else:
        artifact = output / "geometry" / "geometry.manifest"
        flag = "--manifest"
    viewer = tmp_path / "chip-viewer-native"
    viewer.write_text("#!/bin/sh\n", encoding="utf-8")
    viewer.chmod(0o755)
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("ECOS_CHIP_VIEWER_BIN", str(viewer))
    monkeypatch.setattr(chipview, "_STARTUP_CHECK_SECONDS", 0.0)

    class FakeProcess:
        pid = 1234

        def poll(self):
            return None

    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    monkeypatch.setattr(chipview.subprocess, "Popen", fake_popen)
    result = chipview.chipview(_input(selector), _context(workspace))

    assert result.exit_code == 0
    record = result.records[0]
    assert record["status"] == "started"
    assert record["viewer_source"] == "ECOS_CHIP_VIEWER_BIN"
    assert calls[0][0][:3] == [str(viewer), flag, str(artifact)]
    assert calls[0][0][3:5] == ["--mode", "view"]
    if step == "drc":
        assert calls[0][0][5:7] == ["--drc-data", str(drc_data)]


@pytest.mark.parametrize(
    ("domain", "chunk", "embedded"), [(4, 0x000E, True), (4, 0x000F, False), (3, 0x000E, False)]
)
def test_chipview_drc_uses_summary_only_without_embedded_drc(
    tmp_path, monkeypatch, domain, chunk, embedded
):
    workspace = _workspace(tmp_path, step="drc")
    step = workspace / "drc_ecc"
    bundle = step / "output/design.edb"
    bundle.write_bytes(bundle_directory(chunk, domain=domain))
    report = step / "feature/drc.step.json"
    stats = step / "analysis/drc_statis.csv"
    for path in (report, stats):
        path.parent.mkdir()
        path.touch()
    monkeypatch.setattr(chipview, "_resolve_viewer", lambda env: (tmp_path / "viewer", "test"))
    monkeypatch.setattr(chipview, "_require_display", lambda: None)
    launch = Mock(return_value={})
    monkeypatch.setattr(chipview, "_launch_viewer", launch)

    result = chipview.chipview(_input("drc"), _context(workspace))

    assert result.exit_code == 0
    expected = ["--eccdb", str(bundle), "--mode", "view"]
    if not embedded:
        expected.extend(["--drc-data", str(report)])
    expected.extend(["--drc-statis", str(stats), "--map-root", str(report.parent)])
    launch.assert_called_once_with(tmp_path / "viewer", expected, workspace)
