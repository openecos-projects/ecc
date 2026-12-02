"""Harden publishes models from each scenario's real inputs, not renamed TT models."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import harden, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


@pytest.fixture
def model_export(tmp_path, monkeypatch):
    config = tmp_path / "config/sta_ecc.json"
    config.parent.mkdir()
    config.write_text("{}")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project", top_module="core"),
        pdk=PDK(mapping_file=tmp_path / "layers.map"),
    )
    step = build_step(workspace, StepEnum.HARDEN.value, input_def=None, input_verilog=None)
    build_step_space(step)
    items = [
        {
            "corner": "TYP",
            "temperature": 25,
            "rcx_corner": "TYPICAL",
            "liberty_files": ["tt.lib"],
            "spef_file": "tt.spef",
        },
        {
            "corner": "MIN",
            "temperature": -40,
            "rcx_corner": "Cbest",
            "liberty_files": ["ff.lib"],
            "spef_file": "cbest.spef",
        },
    ]
    # An attribute-list spec keeps the mock out of the native capability check.
    native = Mock(spec=dir(EccDbModule))
    native.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")
    native.render_thumbnail_png.side_effect = lambda path: path.write_bytes(b"PNG")

    def write_model(**kwargs):
        for key in ("output_lib_path", "output_min_lib_path"):
            path = kwargs[key]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"libraries": kwargs["lib_paths"], "spef": kwargs["spef_path"], "mode": key}
                )
            )

    native.write_timing_model.side_effect = write_model
    monkeypatch.setattr(runner, "EccSubFlow", Mock())
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: items)
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: native)
    monkeypatch.setattr(runner, "run_analysis", Mock())
    monkeypatch.setattr(
        harden, "step_tcl_path", lambda _ws, _step, *, corner, rc: tmp_path / f"{corner}_{rc}.tcl"
    )
    return workspace, step, items, native


def test_harden_extracts_each_scenario_and_keeps_typical_entry(model_export):
    workspace, step, items, native = model_export
    assert runner.run_harden(workspace, step)
    default_lib = Path(step.output.lib)
    root = default_lib.parent / "timing_models"
    manifest = json.loads((root / "manifest.json").read_text())
    expected = []
    for item, call in zip(items, native.write_timing_model.call_args_list, strict=True):
        scenario = (
            f"{item['corner']}_{str(item['temperature']).replace('-', 'm')}/{item['rcx_corner']}"
        )
        model = root / scenario / "core.lib"
        sdc = workspace.directory / f"{item['corner']}_{item['rcx_corner']}.tcl"
        assert call.kwargs == {
            "output_lib_path": model,
            "output_min_lib_path": model.with_name("core_min.lib"),
            "config": str(workspace.directory / "config/sta_ecc.json"),
            "output_dir": Path(step.data.steps["sta"]) / scenario,
            "lib_paths": item["liberty_files"],
            "min_lib_paths": [],
            "sdc_path": sdc,
            "spef_path": item["spef_file"],
            "design_name": "core",
        }
        expected.append(
            {
                "corner": item["corner"],
                "temperature": item["temperature"],
                "rc_corner": item["rcx_corner"],
                "analysis_mode": "max",
                "path": f"{scenario}/core.lib",
                "min_path": f"{scenario}/core_min.lib",
                "source_libraries": item["liberty_files"],
                "source_min_libraries": [],
                "sdc": str(sdc),
                "spef": item["spef_file"],
            }
        )
    assert manifest == {"schema_version": 2, "models": expected}
    assert default_lib.read_bytes() == (root / "TYP_25/TYPICAL/core.lib").read_bytes()
    assert default_lib.read_bytes() != (root / "MIN_m40/Cbest/core.lib").read_bytes()


def test_harden_exports_gds_with_pdk_libraries(model_export):
    workspace, step, _items, native = model_export
    library = workspace.directory / "pdk.gds"
    library.touch()
    workspace.pdk.gds = [library]

    def export_gds(output_path, **_kwargs):
        output_path.touch()
        return True

    native.gds_save.side_effect = export_gds

    assert runner.run_harden(workspace, step)
    native.gds_save.assert_called_once_with(
        output_path=step.output.gds,
        layer_map_path=workspace.pdk.mapping_file,
        lib_gds_paths=[library],
    )


def test_harden_gds_export_failure_blocks_publication(model_export, monkeypatch):
    workspace, step, _items, native = model_export
    native.gds_save.side_effect = RuntimeError("native export failed")
    sub_flow = Mock()
    monkeypatch.setattr(runner, "EccSubFlow", lambda *_args, **_kwargs: sub_flow)

    with pytest.raises(RuntimeError, match="native export failed"):
        runner.run_harden(workspace, step)

    sub_flow.update_step.assert_called_with(
        step_name=EccSubFlowEnum.run_harden.value, state=StateEnum.Imcomplete
    )
    default_lib = Path(step.output.lib)
    assert not default_lib.exists()
    assert not (default_lib.parent / "timing_models/manifest.json").exists()
    native.save_data.assert_not_called()


def test_failed_model_rerun_does_not_publish_old_catalog(model_export):
    workspace, step, _items, native = model_export
    assert runner.run_harden(workspace, step)
    default_lib = Path(step.output.lib)
    native.write_timing_model.side_effect = RuntimeError("extraction failed")
    with pytest.raises(RuntimeError, match="extraction failed"):
        runner.run_harden(workspace, step)
    assert not default_lib.exists()
    assert not (default_lib.parent / "timing_models/manifest.json").exists()


def test_narrowed_rerun_removes_unselected_models(model_export):
    workspace, step, items, _native = model_export
    assert runner.run_harden(workspace, step)
    items.pop()
    assert runner.run_harden(workspace, step)
    root = Path(step.output.lib).parent / "timing_models"
    assert sorted(path.relative_to(root).as_posix() for path in root.rglob("*.lib")) == [
        "TYP_25/TYPICAL/core.lib",
        "TYP_25/TYPICAL/core_min.lib",
    ]


def test_harden_manifest_failure_is_not_success(model_export, monkeypatch):
    workspace, step, _items, _native = model_export
    monkeypatch.setattr(harden, "json_write", lambda *_: False)
    with pytest.raises(RuntimeError, match="Failed to publish Harden timing-model manifest"):
        runner.run_harden(workspace, step)


def test_harden_fallback_freezes_full_scene_as_both_input_and_output(
    model_export, tmp_path, monkeypatch
):
    from chipcompiler.replay.capture import capture_native, publish

    workspace, step, _items, native = model_export
    attempt = tmp_path / "attempts/harden"
    capture = attempt / "capture"
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.setenv("ECC_REPLAY_SHARED_GEOMETRY", "1")
    scene = {"inst:a": {"kind": "instance", "bbox": [10, 0, 20, 10]}}
    native.replay_geometry.return_value = json.dumps(scene)
    native.save_data.side_effect = None
    native.save_data.return_value = False
    capture_native(native)
    assert json.loads((capture / "native-input.json").read_text())["objects"] == {}

    assert runner.run_harden(workspace, step)

    assert json.loads((capture / "native-input.json").read_text())["objects"] == scene
    assert json.loads((capture / "native-final.json").read_text())["objects"] == scene
    publish(tmp_path, "harden", "harden", "ecc", 100)
    manifest = json.loads((attempt / "manifest.json").read_text())
    final = json.loads((attempt / manifest["frames"][-1]["path"]).read_text())
    assert final["touched"] == []
