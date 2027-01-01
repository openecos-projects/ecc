"""PlaceOpt GP replay frame publishing, motion classification, and adapter capture tests."""

import json
import os
from pathlib import Path
from unittest.mock import Mock

from chipcompiler.data import PDK, OriginDesign, Workspace
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.replay.publish import publish
from chipcompiler.replay.storage import atomic_json
from chipcompiler.runtime.spi.tool import StepReport
from chipcompiler.tools import ecc_placeopt
from chipcompiler.tools.ecc_placeopt import adapter as placeopt_adapter
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities


def _write_gp_frame(
    capture: Path,
    *,
    seq: int,
    elapsed_ns: int,
    subflow: str,
    iteration: int,
    objects: dict,
) -> None:
    atomic_json(
        capture / f"ecc-placeopt-100-{seq}.json",
        {
            "sequence": seq,
            "producer": "ecc-placeopt-100",
            "elapsed_ns": elapsed_ns,
            "step": "placement",
            "phase": "global_placement",
            "subflow": subflow,
            "state_domain": "gp_iteration",
            "scope": "placement_positions",
            "metrics": {"iteration": iteration, "hpwl": 1000.0 - iteration, "overflow": 0.1},
            "objects": objects,
        },
    )


def _make_placeopt_workspace_and_step(tmp_path: Path, step_name: str = "placement"):
    pdk_root = tmp_path / "pdk"
    pdk_root.mkdir()
    pdk = PDK(
        name="ics55",
        root=pdk_root,
        tech=pdk_root / "tech.lef",
        lefs=[pdk_root / "cells.lef"],
        libs=[pdk_root / "cells.lib"],
    )
    config = {key: tmp_path / f"{key}.json" for key in ("db", "routing", "cts", "sta", "rcx")}
    config["macro_location"] = tmp_path / "macro.tcl"
    templates = Path(ecc_placeopt.__file__).parent / "configs"
    for key, filename in (("placeopt", "placement.json"), ("optimization", "optimization.json")):
        config[key] = tmp_path / filename
        config[key].write_text(json.dumps(tool_config(templates, filename, pdk)))
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="chip", top_module="core"),
        pdk=pdk,
        config=config,
    )
    step = ecc_placeopt.build_step(
        workspace,
        step_name,
        tmp_path / "seed.def",
        tmp_path / "seed.v",
        step_directory=tmp_path / step_name,
    )
    ecc_placeopt.build_step_space(step)
    return workspace, step


def test_placeopt_gp_frames_preserve_floorplan_metadata_and_classify_motion(tmp_path):
    root = tmp_path / "replay"
    capture = root / "attempts/a/capture"
    capture.mkdir(parents=True)
    baseline = {
        "die": {"kind": "die", "bbox": [0, 0, 1000, 1000]},
        "core": {"kind": "core", "bbox": [50, 50, 950, 950]},
        "row:0": {"kind": "row", "bbox": [50, 50, 950, 150]},
        "track:m1": {"kind": "track_grid", "layer": "M1", "bbox": [0, 0, 1000, 1000]},
        "pin:clk": {"kind": "pin", "layer": "M2", "bbox": [0, 100, 10, 110]},
        "pdn:vdd": {"kind": "pdn", "layer": "M4", "bbox": [0, 0, 1000, 20]},
        "inst:tap0": {
            "kind": "instance",
            "name": "tap0",
            "master": "TAPCELL",
            "orient": "N",
            "bbox": [50, 50, 70, 150],
            "placed": True,
        },
        "inst:u0": {
            "kind": "instance",
            "name": "u0",
            "master": "INV_X1",
            "orient": "N",
            "bbox": [100, 100, 120, 200],
            "pins": {"A": {"position": [102, 110]}, "Y": {"position": [114, 150]}},
            "placed": True,
        },
        "inst:u1": {
            "kind": "instance",
            "name": "u1",
            "master": "BUF_X2",
            "orient": "N",
            "bbox": [200, 100, 220, 200],
            "pins": {"A": {"position": [202, 110]}, "Y": {"position": [214, 150]}},
            "placed": True,
        },
        "inst:sram0": {
            "kind": "macro",
            "name": "sram0",
            "master": "SRAM_1K",
            "orient": "FS",
            "bbox": [400, 400, 600, 600],
            "placed": True,
        },
    }
    atomic_json(
        capture / "native-input.json",
        {
            "sequence": 0,
            "elapsed_ns": 10,
            "phase": "input_database",
            "subflow": "load data",
            "state_domain": "native_input",
            "objects": baseline,
        },
    )
    # PlaceOpt GP frames emit movable instances + macros (with optional GP cell padding).
    _write_gp_frame(
        capture,
        seq=0,
        elapsed_ns=100,
        subflow="coarse_gp",
        iteration=30,
        objects={
            "inst:u0": {
                "kind": "instance",
                "name": "u0",
                "bbox": [130, 110, 150, 210],
                "placed": True,
            },
            "inst:u1": {
                "kind": "instance",
                "name": "u1",
                "bbox": [230, 110, 254, 210],
                "placed": True,
            },
            "inst:sram0": {
                "kind": "macro",
                "name": "sram0",
                "bbox": [400, 400, 600, 600],
                "placed": True,
            },
        },
    )
    _write_gp_frame(
        capture,
        seq=1,
        elapsed_ns=200,
        subflow="coarse_gp",
        iteration=60,
        objects={
            "inst:u0": {
                "kind": "instance",
                "name": "u0",
                "bbox": [160, 120, 180, 220],
                "placed": True,
            },
            "inst:u1": {
                "kind": "instance",
                "name": "u1",
                "bbox": [260, 120, 284, 220],
                "placed": True,
            },
            "inst:sram0": {
                "kind": "macro",
                "name": "sram0",
                "bbox": [400, 400, 600, 600],
                "placed": True,
            },
        },
    )
    _write_gp_frame(
        capture,
        seq=2,
        elapsed_ns=300,
        subflow="fine_gp",
        iteration=90,
        objects={
            "inst:u0": {
                "kind": "instance",
                "name": "u0",
                "bbox": [170, 120, 190, 220],
                "placed": True,
            },
            "inst:u1": {
                "kind": "instance",
                "name": "u1",
                "bbox": [270, 120, 294, 220],
                "placed": True,
            },
            "inst:sram0": {
                "kind": "macro",
                "name": "sram0",
                "bbox": [400, 400, 600, 600],
                "placed": True,
            },
        },
    )
    _write_gp_frame(
        capture,
        seq=3,
        elapsed_ns=400,
        subflow="fine_gp",
        iteration=120,
        objects={
            "inst:u0": {
                "kind": "instance",
                "name": "u0",
                "bbox": [175, 120, 195, 220],
                "placed": True,
            },
            "inst:u1": {
                "kind": "instance",
                "name": "u1",
                "bbox": [275, 120, 299, 220],
                "placed": True,
            },
            "inst:sram0": {
                "kind": "macro",
                "name": "sram0",
                "bbox": [400, 400, 600, 600],
                "placed": True,
            },
        },
    )
    final_objects = {
        **baseline,
        "inst:u0": {
            **baseline["inst:u0"],
            "bbox": [180, 120, 200, 220],
            "pins": {"A": {"position": [182, 130]}, "Y": {"position": [194, 170]}},
        },
    }
    atomic_json(
        capture / "native-final.json",
        {
            "sequence": 0,
            "elapsed_ns": 500,
            "phase": "committed_database",
            "subflow": "save data",
            "state_domain": "native_committed",
            "objects": final_objects,
        },
    )
    (capture / "subflows.jsonl").write_text(
        "\n".join(
            json.dumps(event)
            for event in (
                {"name": "load data", "state": "Success", "elapsed_ns": 15},
                {"name": "run placement", "state": "Ongoing", "elapsed_ns": 20},
                {"name": "run placement", "state": "Success", "elapsed_ns": 450},
                {"name": "save data", "state": "Success", "elapsed_ns": 500},
            )
        )
        + "\n",
        encoding="utf-8",
    )

    publish(root, "a", "placement", "placeopt", 500)
    manifest = json.loads((root / "attempts/a/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["capabilities"]["geometry"] == "sampled_process"
    assert manifest["subflows"] == ["load data", "coarse_gp", "fine_gp", "save data"]
    frames = manifest["frames"]
    assert [f["iteration"] for f in frames] == [None, 30, 60, 90, 120, None]
    assert [f["object_count"] for f in frames] == [len(baseline)] * 6
    # Consecutive GP iterations in the same subflow classify as smooth motion clips.
    assert frames[2]["clip_kind"] == "motion"
    assert frames[4]["clip_kind"] == "motion"

    # Confirm frame 1 preserves metadata, translated pins (incl. padded cells), and fixed objects.
    f0 = json.loads((root / "attempts/a" / frames[0]["path"]).read_text(encoding="utf-8"))
    f1 = json.loads((root / "attempts/a" / frames[1]["path"]).read_text(encoding="utf-8"))
    assert f1["remove"] == []
    assert f1["translate"] == {"inst:u0": [30, 10]}
    assert f1["upsert"]["inst:u1"]["pins"] == {
        "A": {"position": [232, 120]},
        "Y": {"position": [244, 160]},
    }
    assert set(f0["upsert"]) == set(baseline)


def test_execute_workspace_step_captures_input_and_clears_offset_only_when_replay_active(
    tmp_path, monkeypatch
):
    workspace, step = _make_placeopt_workspace_and_step(tmp_path, "placement")
    binary = tmp_path / "ecc-placeopt"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setattr(placeopt_adapter, "find_placeopt_binary", lambda: binary)
    monkeypatch.setattr(
        placeopt_adapter,
        "probe_capabilities",
        lambda _b: PlaceOptCapabilities(version="0.2.0", sta_backends=("opensta",)),
    )
    monkeypatch.setattr(placeopt_adapter, "publish_outputs", lambda *a, **kw: True)

    events: list[tuple[str, object]] = []
    captured_env: dict[str, str | None] = {}

    fake_adapter = Mock(spec=placeopt_adapter.PlaceOptToolAdapter)

    def fake_prepare(request, inputs):
        events.append(("prepare", os.environ.get("ECC_REPLAY_OFFSET_NS")))
        captured_env["offset"] = os.environ.get("ECC_REPLAY_OFFSET_NS")
        return Mock()

    fake_adapter.prepare.side_effect = fake_prepare
    fake_adapter.execute.side_effect = lambda prepared, runner: StepReport(
        step.name, "att1", "placeopt", "ok"
    )

    def fake_capture_db(ws, st, *, final=False):
        if os.environ.get("ECC_REPLAY_CAPTURE_DIR"):
            events.append(("capture_db", final))

    def fake_capture_native(mod, *, final=False):
        if os.environ.get("ECC_REPLAY_CAPTURE_DIR"):
            events.append(("capture_native", final))

    monkeypatch.setattr("chipcompiler.replay.capture.capture_step_database", fake_capture_db)
    monkeypatch.setattr("chipcompiler.replay.capture.capture_native", fake_capture_native)

    # Replay enabled with ecc_module=None: captures input DB and clears stale offset first.
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "capture"))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "100")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "9999")
    report = placeopt_adapter.execute_workspace_step(fake_adapter, workspace, step, None)
    assert report.status == "ok"
    assert events == [
        ("capture_db", False),
        ("prepare", None),
    ]
    assert captured_env["offset"] is None

    # Replay enabled with existing ecc_module: reuses open module via capture_native().
    events.clear()
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "9999")
    report2 = placeopt_adapter.execute_workspace_step(fake_adapter, workspace, step, Mock())
    assert report2.status == "ok"
    assert events == [
        ("capture_native", False),
        ("prepare", None),
    ]

    # Replay disabled: zero capture.
    events.clear()
    monkeypatch.delenv("ECC_REPLAY_CAPTURE_DIR", raising=False)
    monkeypatch.delenv("ECC_REPLAY_START_NS", raising=False)
    monkeypatch.delenv("ECC_REPLAY_OFFSET_NS", raising=False)
    report3 = placeopt_adapter.execute_workspace_step(fake_adapter, workspace, step, None)
    assert report3.status == "ok"
    assert events == [("prepare", None)]
