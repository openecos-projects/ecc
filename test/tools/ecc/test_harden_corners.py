"""Harden timing model planning, dispatch and cancellation."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.tools.ecc import corner_runner, harden, runner
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.module import ECCToolsModule


@pytest.fixture
def parallel_export(model_export, monkeypatch):
    workspace, step, items, _native = model_export
    step.input.def_ = workspace.directory / "core.def"
    step.input.def_.touch()
    items[0]["min_liberty_files"] = items[1]["liberty_files"]
    monkeypatch.setattr(harden, "corner_workers", lambda _: 2)
    return model_export


@pytest.mark.parametrize("bundle", [False, True])
def test_parallel_harden_publishes_in_plan_order(parallel_export, monkeypatch, bundle):
    workspace, step, items, native = parallel_export
    if bundle:
        step.input.db = workspace.directory / "current.edb"
        step.input.db.touch()
        native.loaded_from_bundle.return_value = True
    items.reverse()
    stale = step.data.steps["sta"] / "TYP_25/TYPICAL/timing_characterizer/core_min.lib"
    stale.parent.mkdir(parents=True)
    stale.touch()
    worker = Mock(spec=ECCToolsModule)
    worker.write_timing_model.side_effect = native.write_timing_model.side_effect
    cancelled = Mock()
    monkeypatch.setattr(harden, "check_cancelled", cancelled)

    def run(spec, handler, jobs, workers, check):
        if bundle:
            assert spec.bundle_path == step.input.db and spec.netlist_only
        else:
            assert spec.def_path == str(step.input.def_)
        assert handler is harden._run_harden_job
        assert workers == 2
        assert [job.supervision for job in jobs] == [
            Corner("harden", "MIN", "Cbest", "-40"),
            Corner("harden", "TYP", "TYPICAL", "25"),
        ]
        assert not stale.exists()
        assert len({job.work_dir for job in jobs}) == len({job.feature_dir for job in jobs}) == 2
        assert len({job.log_path for job in jobs}) == 2
        for job, item in zip(jobs, items, strict=True):
            assert job.liberty_key == tuple(
                item["liberty_files"] + item.get("min_liberty_files", [])
            )
            for directory in (job.work_dir, job.feature_dir, job.log_path.parent):
                assert directory.is_dir()
        check()
        for job in reversed(jobs):
            handler(worker, job)

    monkeypatch.setattr(harden, "run_corner_pool", run)
    assert runner.run_harden(workspace, step)
    cancelled.assert_called_once_with(workspace)
    native.write_timing_model.assert_not_called()
    native.write_abstract_lef.assert_called_once()
    native.gds_save.assert_called_once()
    root = step.output.lib.parent / "timing_models"
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["schema_version"] == 2
    assert [m["path"] for m in manifest["models"]] == [
        "MIN_m40/Cbest/core.lib",
        "TYP_25/TYPICAL/core.lib",
    ]
    assert manifest["models"][1]["source_min_libraries"] == items[1]["min_liberty_files"]
    assert step.output.lib.read_bytes() == (root / "TYP_25/TYPICAL/core.lib").read_bytes()


def test_parallel_harden_wraps_worker_error(parallel_export, monkeypatch):
    workspace, step, _items, native = parallel_export
    monkeypatch.setattr(harden, "run_corner_pool", Mock(side_effect=RuntimeError("worker failed")))
    with pytest.raises(StepDiagnosticError, match="worker failed") as caught:
        runner.run_harden(workspace, step)
    error = caught.value.error
    root = step.output.lib.parent / "timing_models"
    assert (error.code, error.substage) == ("harden.export_failed", "timing_lib")
    assert error.facts == {"reason": "export_failed", "output": str(root)}
    native.write_abstract_lef.assert_not_called()
    assert not step.output.lib.exists() and not (root / "manifest.json").exists()


@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_parallel_harden_requires_both_outputs(parallel_export, monkeypatch, damage):
    workspace, step, _items, native = parallel_export

    def run(_spec, handler, jobs, *_args, **_kwargs):
        for job in jobs:
            handler(native, job)
        path = jobs[-1].output_min_lib_path
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"")

    monkeypatch.setattr(harden, "run_corner_pool", run)
    with pytest.raises(StepDiagnosticError, match="core_min.lib") as caught:
        runner.run_harden(workspace, step)
    assert caught.value.error.kind == "outputs_missing"
    native.write_abstract_lef.assert_not_called()
    assert not step.output.lib.exists()


def _spawn_harden_worker(*args):
    # Model a single Liberty slot in the binding and exercise the real worker and writer.
    database = Mock()
    opener = Mock(return_value=database)
    module = ECCToolsModule()
    previous = None
    misses = 0

    def extract(config, options):
        nonlocal previous, misses
        assert options["extract_lib"] and options["reuse_liberty"]
        assert options["temp_directory_path"] == str(module.output_dir)
        opener.assert_called_once()
        if previous != options["liberty_files"]:
            misses += 1
            previous = options["liberty_files"]
        raw = Path(module.output_dir) / "timing_characterizer"
        raw.mkdir()
        record = [os.getpid(), database.run_sta.call_count, misses]
        for mode in ("max", "min"):
            (raw / f"core_{mode}.lib").write_text(json.dumps(record))

    database.run_sta.side_effect = extract
    with (
        patch.object(corner_runner, "ECCToolsModule", return_value=module),
        patch(
            "chipcompiler.tools.ecc.eccdb_module.database_type",
            return_value=Mock(open_lef_def=opener),
        ),
        patch("chipcompiler.tools.ecc.native_steps.eccdb_capability", return_value=True),
    ):
        corner_runner._corner_pool_worker(*args)


@pytest.mark.skipif(sys.platform != "linux", reason="Corner workers require Linux")
def test_spawned_harden_worker_reuses_design_and_prefers_warm_liberty(parallel_export, monkeypatch):
    workspace, step, items, _native = parallel_export
    # A, B, A differ only in min Liberty. Limit headroom to one worker for deterministic order.
    items[1]["liberty_files"] = items[0]["liberty_files"]
    items.append({**items[0], "rcx_corner": "RCworst"})
    (workspace.directory / "TYP_RCworst.tcl").touch()
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: 0)
    monkeypatch.setattr(corner_runner, "_corner_pool_worker", _spawn_harden_worker)
    assert runner.run_harden(workspace, step)
    root = step.output.lib.parent / "timing_models"
    models = json.loads((root / "manifest.json").read_text())["models"]
    records = [json.loads((root / model["path"]).read_text()) for model in models]
    pid = records[0][0]
    assert pid != os.getpid()
    assert records == [[pid, 1, 1], [pid, 3, 2], [pid, 2, 1]]


@pytest.mark.parametrize("override", [{"temperature": 85}, {"rcx_corner": "Cbest "}])
def test_harden_rejects_duplicate_scenario_or_destination_before_export(model_export, override):
    workspace, step, items, native = model_export
    items.append({**items[-1], **override})
    with pytest.raises(StepDiagnosticError, match="Duplicate Harden corner"):
        runner.run_harden(workspace, step)
    native.write_timing_model.assert_not_called()


def test_harden_validates_last_min_lib_before_first_export(model_export):
    workspace, step, items, native = model_export
    items[-1]["min_liberty_files"] = [str(workspace.directory / "missing.lib")]
    with pytest.raises(StepDiagnosticError, match="missing.lib"):
        runner.run_harden(workspace, step)
    native.write_timing_model.assert_not_called()


@pytest.mark.parametrize("completed", [0, 1, 2])
def test_serial_harden_checks_cancellation_at_each_boundary(model_export, monkeypatch, completed):
    workspace, step, _items, native = model_export
    event = Mock()
    event.is_set.side_effect = [False] * completed + [True]
    monkeypatch.setattr(workspace, "_ecc_cancel_event", event, raising=False)
    with pytest.raises(RuntimeError, match="Corner run cancelled"):
        runner.run_harden(workspace, step)
    assert native.write_timing_model.call_count == completed
    native.write_abstract_lef.assert_not_called()
    assert not step.output.lib.exists()
