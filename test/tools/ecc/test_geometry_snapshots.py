"""Optional snapshots leave physical results intact, including in worker-built steps."""

import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.data.parameter import Parameters
from chipcompiler.engine import EngineFlow
from chipcompiler.engine.snapshot.projections import collect_workspace_projections
from chipcompiler.replay.capture import capture_native, capture_step
from chipcompiler.replay.storage import atomic_json, read_json
from chipcompiler.tools import eda
from chipcompiler.tools.ecc import ECCToolsModule, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.clock_tree import clock_tree_stage_for_step
from chipcompiler.tools.ecc.defview import run_defview
from chipcompiler.tools.ecc.execution import database
from chipcompiler.tools.ecc_placeopt import artifacts as placeopt_artifacts
from chipcompiler.tools.geometry import is_geometry_artifact_ready
from chipcompiler.utility import json_write
from test.flow_fixture import current_flow_document
from test.geometry_fixture import write_manifest


@pytest.fixture
def native_snapshot():
    module = Mock(spec=ECCToolsModule)
    module.def_save.side_effect = lambda def_path: Path(def_path).write_text("DEF\n")
    module.verilog_save.side_effect = lambda output_verilog: Path(output_verilog).write_text(
        "module gcd(); endmodule\n"
    )
    module.feature_sammry.side_effect = lambda json_path: json_write(json_path, {})

    def save_geometry(output_dir, **_kwargs):
        write_manifest(Path(output_dir))
        return True

    module.geometry_snapshot_save.side_effect = save_geometry
    return module


def test_legacy_snapshot_binding_rejects_instanced_schema(tmp_path):
    module = object.__new__(ECCToolsModule)
    module.ecc = Mock()
    saved = []

    def save(output_dir):
        saved.append(output_dir)
        return True

    module.ecc.geometry_snapshot_save = save
    assert module.geometry_snapshot_save(tmp_path)
    assert module.geometry_snapshot_save(tmp_path, schema_version=1)
    with pytest.raises(ValueError, match="ecc_py.*schema_version=2"):
        module.geometry_snapshot_save(tmp_path, schema_version=2)
    assert saved == [tmp_path, tmp_path]


def test_direct_thumbnail_is_independent_of_snapshot_and_preserves_hardlinks(tmp_path):
    module = object.__new__(ECCToolsModule)
    module.ecc = Mock()
    module.ecc.geometry_snapshot_save.return_value = True
    original = tmp_path / "previous.png"
    original.write_bytes(b"old")
    image = tmp_path / "step.png"
    image.hardlink_to(original)
    module.ecc.thumbnail_save.side_effect = lambda path: path.write_bytes(b"preview") > 0
    geometry = tmp_path / "geometry"

    assert module.geometry_snapshot_save(geometry, schema_version=2, thumbnail_path=image)
    module.ecc.geometry_snapshot_save.assert_called_once_with(output_dir=geometry, schema_version=2)
    module.ecc.thumbnail_save.assert_called_once_with(image)
    assert (image.read_bytes(), original.read_bytes()) == (b"preview", b"old")


@pytest.mark.parametrize("saved", [True, False])
def test_direct_thumbnail_skipped_without_image_or_on_failed_export(tmp_path, saved):
    module = object.__new__(ECCToolsModule)
    module.ecc = Mock()
    module.ecc.geometry_snapshot_save.return_value = saved
    thumbnail = None if saved else tmp_path / "image.png"
    assert module.geometry_snapshot_save(tmp_path, thumbnail_path=thumbnail) is saved
    module.ecc.geometry_snapshot_save.assert_called_once_with(output_dir=tmp_path)
    module.ecc.thumbnail_save.assert_not_called()


@pytest.mark.parametrize("enabled", [None, True, False], ids=["existing-workspace", "on", "off"])
def test_snapshot_policy_preserves_physical_results(tmp_path, native_snapshot, enabled):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={} if enabled is None else {"geometry": {"snapshot": enabled}}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    assert runner.save_data(workspace, step, native_snapshot)
    capture = enabled is not False
    assert (
        step.output.geometry is not None,
        step.output.geometry_manifest is not None,
        step.output.image is not None,
        native_snapshot.geometry_snapshot_save.called,
    ) == (capture, capture, capture, capture)
    native_snapshot.def_save.assert_called_once_with(def_path=step.output.def_)
    native_snapshot.verilog_save.assert_called_once_with(output_verilog=step.output.verilog)
    native_snapshot.feature_step.assert_called_once_with(
        step=step.name, json_path=step.feature.step
    )
    native_snapshot.report_summary.assert_called_once_with(path=step.report.db)
    for path in (step.output.gds, step.feature.step, step.report.step):
        assert path is not None
        path.write_text("result\n")
    assert EngineFlow(workspace).check_step_result(step)


@pytest.mark.parametrize(
    "step_name", [StepEnum.POST_FLOORPLAN.value, StepEnum.CTS.value, StepEnum.FILLER.value]
)
def test_disabled_snapshot_also_disables_clock_tree_capture(tmp_path, step_name):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": False, "clock_tree": True}}),
    )
    assert clock_tree_stage_for_step(workspace, step_name) is None
    workspace.parameters.data["geometry"]["snapshot"] = True
    assert clock_tree_stage_for_step(workspace, step_name) == step_name


def test_explicit_defview_still_exports_geometry(tmp_path, native_snapshot, monkeypatch):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"mode": "off"}}),
    )
    step = build_step(workspace, StepEnum.DEFVIEW.value, None, None)
    build_step_space(step)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.defview.get_eda_instance", lambda **_: native_snapshot
    )
    assert run_defview(workspace, step)
    native_snapshot.geometry_snapshot_save.assert_called_once_with(
        output_dir=step.output.geometry, thumbnail_path=step.output.image
    )
    assert EngineFlow(workspace).check_step_result(step)


@pytest.mark.parametrize("step_name", ["post_floorplan", "cts", "filler"])
def test_headless_stage_only_completion_and_projection(
    tmp_path, native_snapshot, monkeypatch, step_name
):
    monkeypatch.setattr(database, "publish_reused_geometry", Mock(side_effect=AssertionError))
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="chip"),
        parameters=Parameters(data={"geometry": {"mode": "lazy", "clock_tree": True}}),
    )
    step = build_step(workspace, step_name, None, None)
    build_step_space(step)
    assert step.output.geometry and step.output.def_ and step.output.dir
    manifest = write_manifest(step.output.geometry)
    assert runner.save_data(workspace, step, native_snapshot)
    native_snapshot.geometry_snapshot_save.assert_not_called()
    native_snapshot.thumbnail_save.assert_called_once_with(step.output.image)
    assert not manifest.exists()
    path = manifest.with_name("headless.json")
    marker = json.loads(path.read_text())
    assert marker == {
        "mode": "headless",
        "step": step_name,
        "attempt_id": marker["attempt_id"],
        "schema_version": 2,
        "ready": True,
        "def": step.output.def_.name,
        "sidecars_dir": f"geometry_sidecars/{marker['attempt_id']}",
    }
    sidecars = step.output.dir / marker["sidecars_dir"]
    assert json.loads((sidecars / "clock_tree_request.json").read_text()) == {
        "stage": step_name,
        "graph": None,
    }
    flow = EngineFlow(workspace)
    assert flow.check_step_result(step)
    workspace.flow.data = current_flow_document(
        [{"name": step_name, "tool": "ecc", "state": "Success"}]
    )
    projection = collect_workspace_projections(workspace, "ws")
    asset = next(a for a in projection["artifacts"] if a["kind"] == "layout_geometry")
    assert asset["materializable"] is True
    assert (asset["availability"], asset["reference"]) == (
        "available",
        str(path.relative_to(tmp_path)),
    )
    for change in (
        {"schema_version": 1},
        {"schema_version": 2.0},
        {"ready": 1},
        {"def": "../evil.def"},
        {"sidecars_dir": "geometry_sidecars/other"},
    ):
        path.write_text(json.dumps(marker | change))
        assert not flow.check_step_result(step)
    path.write_text(json.dumps(marker))
    step.output.def_.unlink()
    assert not is_geometry_artifact_ready(manifest)


@pytest.mark.parametrize("guard", ["ECC_REPLAY_SHARED_GEOMETRY", "ECC_REPLAY_CAPTURE_DIR"])
def test_headless_replay_freeze_and_invalid_mode(tmp_path, monkeypatch, native_snapshot, guard):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    workspace.parameters.data["geometry"] = {"mode": "lazy"}
    step = build_step(workspace, "sta", None, None)
    build_step_space(step)
    monkeypatch.setenv(guard, "1" if guard == "ECC_REPLAY_SHARED_GEOMETRY" else str(tmp_path))
    monkeypatch.setattr("chipcompiler.replay.capture.capture_native", Mock())
    assert runner.save_data(workspace, step, native_snapshot)
    native_snapshot.geometry_snapshot_save.assert_called_once()
    assert step.output.geometry_manifest
    assert not step.output.geometry_manifest.with_name("headless.json").exists()
    workspace.parameters.data["geometry"]["mode"] = "invalid"
    with pytest.raises(ValueError, match="geometry.mode"):
        runner.save_data(workspace, step, native_snapshot)


def test_disabled_layout_image_does_not_load_renderer(tmp_path, monkeypatch):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": False}}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    load_tool = Mock()
    monkeypatch.setattr(eda, "load_tool", load_tool)
    assert eda.save_layout_image(workspace, step)
    load_tool.assert_not_called()


def test_layout_image_without_gds_does_not_degrade_non_gds_steps(tmp_path, monkeypatch):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"geometry": {"snapshot": True}}),
    )
    step = build_step(workspace, StepEnum.PLACEMENT.value, None, None, tool="placeopt")
    load_tool = Mock()
    monkeypatch.setattr(eda, "load_tool", load_tool)
    assert eda.save_layout_image(workspace, step) is True
    load_tool.assert_not_called()


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_routing_replay_requires_snapshot_and_reuses_the_result(
    tmp_path, native_snapshot, record, snapshot
):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(
            data={"geometry": {"snapshot": snapshot}, "replay": {"enabled": record}}
        ),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    native_snapshot.ecc = Mock()
    native_snapshot.ecc.replay_geometry.return_value = json.dumps(
        {"inst:u": {"kind": "instance", "bbox": [0, 0, 1, 1]}}
    )
    with capture_step(workspace, step) as outcome:
        outcome["ok"] = runner.save_data(workspace, step, native_snapshot)
    assert outcome["ok"]
    assert native_snapshot.geometry_snapshot_save.called is snapshot
    native_snapshot.ecc.replay_geometry.assert_not_called()
    assert step.output.dir is not None
    root = step.output.dir / "geometry/replay"
    enabled = record and snapshot
    assert root.exists() is enabled
    if enabled:
        pointer = json.loads((root / "manifest.json").read_text())
        assert pointer["status"] == "complete"
        manifest = json.loads((root / pointer["manifest"]).read_text())
        (frame,) = manifest["frames"]
        assert (frame["geometry_ref"], frame["encoding"]) == ("final", "json+geometry_ref")
        assert manifest["shared_geometry"]["manifest"] == "geometry.manifest"


def test_placeopt_routing_replays_frozen_input_without_loading_input_db(
    tmp_path, native_snapshot, monkeypatch
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = build_step(workspace, StepEnum.ROUTING.value, None, None, tool="placeopt")
    build_step_space(step)
    source = write_manifest(tmp_path / "cts_placeopt/output/geometry", epoch=1)
    native_snapshot.ecc = Mock()
    monkeypatch.setattr(placeopt_artifacts, "reload_step_database", lambda *_: native_snapshot)

    # The external router only opens the committed design in the Python worker.
    with capture_step(workspace, step, resolve_input_geometry=lambda *_: source) as outcome:
        outcome["ok"] = placeopt_artifacts.reload_and_publish_step_artifacts(workspace, step, None)

    assert outcome["ok"]
    native_snapshot.ecc.replay_geometry.assert_not_called()
    assert step.output.geometry is not None
    root = step.output.geometry / "replay"
    pointer = read_json(root / "manifest.json")
    recording = read_json(root / pointer["manifest"])
    assert [frame["geometry_ref"] for frame in recording["frames"]] == ["input", "final"]


@pytest.mark.parametrize(
    "case", ["first", "middle", "last", "unrelated", "no-input", "incomplete", "repair", "zero"]
)
def test_filler_always_records_committed_database(tmp_path, native_snapshot, monkeypatch, case):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={"geometry": {"clock_tree": False}}),
    )
    step = build_step(workspace, StepEnum.FILLER.value, None, None)
    build_step_space(step)
    assert step.output.dir is not None
    root = step.output.dir / "geometry/replay"
    cell = {"kind": "instance", "bbox": [0, 0, 1, 1]}
    rows = {} if case == "zero" else {k: cell for k in ("first", "middle", "last")}
    committed = {"base": cell}

    def insert(**_):
        committed.update(rows)
        capture = Path(os.environ["ECC_REPLAY_CAPTURE_DIR"])
        for i, key in enumerate(rows):
            if key == case:
                continue
            unrelated = case == "unrelated"
            atomic_json(
                capture / f"ecc-tools-{i}.json",
                dict(
                    producer="ecc-tools-1",
                    sequence=i,
                    elapsed_ns=i,
                    phase="other" if unrelated else "row",
                    state_domain="algorithm_state",
                    subflow="filler",
                    scope="patch",
                    objects={} if unrelated else {key: cell},
                ),
            )
        return True

    def repair(step_json, **_):
        if case == "repair":
            committed["diode"] = cell
        report = (
            {}
            if case == "incomplete"
            else {"inserted_diodes": int(case == "repair"), "inserted_stubs": 0}
        )
        atomic_json(step_json, report)
        return True

    def save_geometry(output_dir, **_):
        write_manifest(output_dir)
        atomic_json(output_dir / "geometry.instances.bin", committed)
        return True

    native_snapshot.geometry_snapshot_save.side_effect = save_geometry
    native_snapshot.ecc = Mock()
    native_snapshot.run_filler.side_effect = insert
    native_snapshot.repair_antenna.side_effect = repair
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: native_snapshot)
    monkeypatch.setattr(runner, "merge_pdk_cell_layouts", lambda *_: True)
    monkeypatch.setattr(runner, "run_analysis", lambda **_: None)
    with capture_step(workspace, step) as outcome:
        if case != "no-input":
            native_snapshot.ecc.replay_geometry.return_value = json.dumps({"base": cell})
            capture_native(native_snapshot)
        outcome["ok"] = runner.run_filler(workspace, step)
    assert outcome["ok"]
    assert native_snapshot.ecc.replay_geometry.call_count == int(case != "no-input")
    pointer = read_json(root / "manifest.json")
    assert pointer["status"] == "complete"
    manifest = root / pointer["manifest"]
    recording = read_json(manifest)
    final = recording["frames"][-1]
    assert (final["geometry_ref"], final["state_domain"]) == ("final", "native_committed")
    assert read_json(manifest.parent / final["path"])["upsert"] == {}
    assert "geometry.instances.bin" in recording["shared_geometry"]["files"]
    assert read_json(root.parent / "geometry.instances.bin") == {
        "base": cell,
        **rows,
        **({"diode": cell} if case == "repair" else {}),
    }


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip-display"])
def test_display_policy_keeps_geometry_and_feature_extraction(tmp_path, native_snapshot, skip):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={"skip_display_plots": skip}),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    assert runner.save_data(workspace, step, native_snapshot)
    assert step.output.geometry_manifest is not None
    assert step.output.geometry_manifest.is_file()
    assert native_snapshot.geometry_snapshot_save.call_args.kwargs["thumbnail_path"] == (
        None if skip else step.output.image
    )
    native_snapshot.feature_step.assert_called_once_with(
        step=step.name, json_path=step.feature.step
    )
    native_snapshot.report_summary.assert_called_once_with(path=step.report.db)


def test_harden_layout_omits_thumbnail_only(tmp_path, native_snapshot):
    from chipcompiler.tools.ecc.harden_layout import save_harden_layout

    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(data={"skip_display_plots": True}),
    )
    step = build_step(workspace, StepEnum.HARDEN.value, None, None)
    build_step_space(step)
    if step.output.image is not None:
        step.output.image.write_text("stale thumbnail")
    assert step.output.geometry is not None
    marker = step.output.geometry / "headless.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("stale")
    save_harden_layout(workspace, step, native_snapshot)
    assert not marker.exists()
    native_snapshot.geometry_snapshot_save.assert_called_once_with(
        output_dir=step.output.geometry,
        thumbnail_path=None,
    )
    assert step.output.geometry_manifest is not None
    assert step.output.geometry_manifest.is_file()
    assert step.output.image is None or not step.output.image.exists()
