import json
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.command_handlers import chipview
from chipcompiler.cli.core.inputs import ChipviewInput, OutputOptions, ProjectOptions
from chipcompiler.cli.core.types import CommandContext, OutputMode
from test.flow_fixture import current_flow_document
from test.geometry_fixture import V2_COUNTS, V2_FILES, write_manifest


def _context(workspace: Path) -> CommandContext:
    return CommandContext(
        project_dir=str(workspace.parent),
        project=str(workspace.parent),
        run_dir=str(workspace),
        run_id=workspace.name,
        output_mode=OutputMode.TEXT,
    )


def _workspace(tmp_path: Path, *, step: str = "routing", version: int = 2) -> Path:
    workspace = tmp_path / "workspace"
    tool = "placeopt" if step == "routing" else "ecc"
    step_dir = workspace / f"{step}_{tool}" / "output"
    write_manifest(step_dir / "geometry", version)
    (workspace / "home").mkdir(parents=True)
    flow = current_flow_document([{"name": step, "tool": tool, "state": "Success"}])
    (workspace / "home" / "flow.json").write_text(json.dumps(flow), encoding="utf-8")
    return workspace


def _input(step: str = "routing") -> ChipviewInput:
    return ChipviewInput(
        output=OutputOptions(),
        project=ProjectOptions(),
        step=step,
    )


def test_materialize_only_cli_json_without_viewer(tmp_path, manifest_stubs, capsys, monkeypatch):
    workspace = _workspace(tmp_path)
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, workspace.name)])
    monkeypatch.delenv("DISPLAY", raising=False)
    code = cli_main.run(
        [
            "chipview",
            "--project",
            str(tmp_path),
            "--workspace",
            workspace.name,
            "--step",
            "routing",
            "--materialize-only",
            "--json",
        ]
    )
    (result,) = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["disk_bytes"] > 0 and result["timings_ms"]["total"] > 0
    assert result == {
        "manifest": str(workspace / "routing_placeopt/output/geometry/geometry.manifest"),
        "cache_hit": True,
        "schema_version": 2,
        "disk_bytes": result["disk_bytes"],
        "timings_ms": result["timings_ms"],
    }


def test_materialize_only_cold_cli_uses_declared_workspace_def(
    edit_workspace, manifest_stubs, monkeypatch, capsys
):
    from chipcompiler.engine.workspace.edit import worker

    project = edit_workspace.parent
    name = edit_workspace.name
    manifest_stubs.write(project, [manifest_stubs.entry(project, name)])
    (source,) = edit_workspace.glob("*/output/gcd_routing.def.gz")
    manifest = source.parent / "geometry/geometry.manifest"
    manifest.unlink()
    source.with_name("a.pre_edit.def.gz").write_bytes(b"not the published DEF")

    def export(self, output_dir, *, schema_version, **kwargs):
        assert self.design == b"original"
        write_manifest(output_dir, schema_version, epoch=8)
        return True

    monkeypatch.setattr(worker.ECCToolsModule, "geometry_snapshot_save", export)
    args = [
        "chipview",
        "--project",
        str(project),
        "--workspace",
        name,
        "--step",
        "routing",
        "--materialize-only",
        "--json",
    ]
    for hit in (False, True):
        code = cli_main.run(args)
        (result,) = json.loads(capsys.readouterr().out)
        assert code == 0, result
        assert (result["manifest"], result["cache_hit"], result["schema_version"]) == (
            str(manifest),
            hit,
            2,
        )


def test_chipview_materializes_before_viewer(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    manifest = workspace / "routing_placeopt/output/geometry/geometry.manifest"
    manifest.unlink()
    (manifest.parent.parent / "gcd_routing.def.gz").write_bytes(b"design")

    def materialize(root, name):
        assert (root, name) == (workspace, "routing")
        return {"manifest": str(write_manifest(manifest.parent))}

    monkeypatch.setattr(chipview, "materialize_step_geometry", materialize)
    monkeypatch.setattr(chipview, "_resolve_viewer", lambda env: (Path("viewer"), "test"))
    monkeypatch.setattr(chipview, "_require_display", lambda: None)
    monkeypatch.setattr(chipview, "_launch_viewer", lambda *args: {"pid": 42})
    result = chipview.chipview(_input("routing_placeopt"), _context(workspace))
    assert result.records[0]["pid"] == 42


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
    workspace = _workspace(tmp_path, version=1)
    manifest = workspace / "routing_placeopt/output/geometry/geometry.manifest"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("geometry.view.bin", "missing.view.bin"),
        encoding="utf-8",
    )
    monkeypatch.setenv("DISPLAY", ":99")

    result = chipview.chipview(_input("routing"), _context(workspace))

    assert result.exit_code != 0
    assert result.records[0]["error"] == "chipview_geometry_invalid"
    assert "view" in result.records[0]["reason"]


@pytest.mark.parametrize(
    "key,value",
    [
        *((key, None) for key in (*V2_FILES, *V2_COUNTS, "grids")),
        ("view", ""),
        ("view", "geometry.meta.bin"),
        ("instance_count", "-1"),
        ("wire_count", "-1"),
        ("schema_version", "99"),
        ("via_instances", "../outside.bin"),
    ],
)
def test_chipview_rejects_invalid_v2_manifest(tmp_path, key, value):
    workspace = _workspace(tmp_path)
    manifest = workspace / "routing_placeopt/output/geometry/geometry.manifest"
    (manifest.parent.parent / "outside.bin").touch()
    lines = [line for line in manifest.read_text().splitlines() if not line.startswith(f"{key}=")]
    if value is not None:
        lines.append(f"{key}={value}")
    manifest.write_text("\n".join(lines))

    result = chipview.chipview(_input(), _context(workspace))

    assert result.records[0]["error"] == "chipview_geometry_invalid"
    assert key in result.records[0]["reason"]


@pytest.mark.parametrize("invalid_path", ["absolute", "symlink", "duplicate"])
def test_chipview_rejects_unsafe_or_ambiguous_v2_paths(tmp_path, invalid_path):
    workspace = _workspace(tmp_path)
    geometry = workspace / "routing_placeopt/output/geometry"
    manifest = geometry / "geometry.manifest"
    instances = geometry / V2_FILES["instances"]
    if invalid_path == "absolute":
        manifest.write_text(manifest.read_text().replace(instances.name, str(instances)))
    elif invalid_path == "symlink":
        instances.unlink()
        instances.symlink_to(workspace / "home/flow.json")
    else:
        manifest.write_text(f"instances=../outside.bin\n{manifest.read_text()}")

    result = chipview.chipview(_input(), _context(workspace))
    assert result.records[0]["error"] == "chipview_geometry_invalid"
    assert "instances" in result.records[0]["reason"]


# A directory or the step name selects the step.
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("selector", ["routing_placeopt", "routing"])
def test_chipview_launches_viewer_with_geometry_manifest(tmp_path, monkeypatch, selector, version):
    workspace = _workspace(tmp_path, version=version)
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
    manifest = workspace / "routing_placeopt/output/geometry/geometry.manifest"
    assert calls[0][0][:3] == [str(viewer), "--manifest", str(manifest)]
    assert calls[0][0][-2:] == ["--mode", "view"]


@pytest.mark.parametrize(
    "step,sidecars",
    [
        (
            "drc",
            {"--drc-data": "output/geometry/check.bin", "--drc-statis": "analysis/drc_statis.csv"},
        ),
        (
            "antenna_check",
            {
                "--antenna-data": "feature/antenna_check.step.json",
                "--antenna-statis": "analysis/antenna_statis.csv",
            },
        ),
        ("lvs", {"--lvs-data": "feature/lvs.step.json"}),
        ("sta", {"--sta-feature-dir": "feature"}),
    ],
)
def test_chipview_launches_with_step_sidecars(tmp_path, monkeypatch, step, sidecars):
    workspace = _workspace(tmp_path, step=step)
    root = workspace / f"{step}_ecc"
    for flag, relative in sidecars.items():
        path = root / relative
        if flag == "--sta-feature-dir":
            path.mkdir()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    if step == "drc":
        with (root / "output/geometry/geometry.manifest").open("a") as stream:
            stream.write("drc=check.bin\n")
    monkeypatch.setattr(chipview, "_resolve_viewer", lambda env: (Path("viewer"), "test"))
    monkeypatch.setattr(chipview, "_require_display", lambda: None)
    calls = []

    def launch(viewer, args, directory):
        calls.append(args)
        return {}

    monkeypatch.setattr(chipview, "_launch_viewer", launch)
    assert chipview.chipview(_input(step), _context(workspace)).exit_code == 0
    (args,) = calls
    assert {flag: args[args.index(flag) + 1] for flag in sidecars} == {
        flag: str(root / relative) for flag, relative in sidecars.items()
    }
