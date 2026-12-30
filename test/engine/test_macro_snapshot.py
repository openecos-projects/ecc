"""Real ECCDB workspace publication, replay and recovery."""

import gzip
from pathlib import Path

import pytest

from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.workspace.macro_location import parse_macro_location_tcl
from chipcompiler.engine import (
    EngineFlow,
    WorkspaceLifecycleError,
    apply_workspace_parameters,
    create_workspace_from_spec,
)
from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace import configuration
from chipcompiler.engine.workspace.macro_snapshot import macro_snapshot_paths
from test.engine.workspace_fixture import workspace_spec_fixture

PLACEMENTS = [
    {"instance": "U0", "x": 107.175, "y": 3.624, "orientation": "R90"},
    {"instance": "U1", "x": 1306.217, "y": 6.217, "orientation": "MY90"},
]


def test_no_snapshot_paths_before_flow_is_created(tmp_path):
    assert list(macro_snapshot_paths(tmp_path)) == []


@pytest.fixture
def published(tmp_path, minimal_ics55_pdk_factory):
    native = pytest.importorskip("ecc_tools_bin.ecc_py")
    if not hasattr(native, "eccdb"):
        pytest.skip("requires an ECCDB runtime")
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    ws = create_workspace_from_spec(tmp_path / "workspace", spec, bindings, "create-1")
    flow = EngineFlow(ws)
    for step in flow.workspace.flow.steps()[:4]:
        step["state"] = "Success"
    assert flow.save()
    row = ws.flow.get_step("macro_placement")
    assert row is not None
    output = Path(ws.directory) / recorded_step_directory(row) / "output"
    output.mkdir(parents=True, exist_ok=True)
    lef = tmp_path / "macro.lef"
    lef.write_text("""VERSION 5.8 ;
UNITS DATABASE MICRONS 1000 ; END UNITS
MACRO RAM
 CLASS BLOCK ;
 ORIGIN 0 0 ;
 SIZE 2 BY 1 ;
 SYMMETRY X Y R90 ;
END RAM
END LIBRARY
""")
    design = tmp_path / "macro.def"
    design.write_text("""VERSION 5.8 ;
DESIGN gcd ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 2000000 14000 ) ;
COMPONENTS 2 ;
 - U0 RAM + PLACED ( 3000 4000 ) N ;
 - U1 RAM + PLACED ( 11000 8000 ) N ;
END COMPONENTS
END DESIGN
""")
    db = native.eccdb.Database.open_lef_def([lef], design)
    bundle = output / "design.edb"
    db.write_binary(bundle)
    db.write_def(output / f"{ws.design.name}_macro_placement.def.gz")
    snapshot = read_engineering_snapshot(ws)
    create_engineering_snapshot(
        ws, workspace_id=snapshot["workspaceId"], workspace_revision=snapshot["workspaceRevision"]
    )
    return ws, snapshot["workspaceRevision"], bundle, native.eccdb.Database


def _commit(ws, revision, placements=PLACEMENTS, command="commit"):
    return apply_workspace_parameters(
        ws.directory,
        revision,
        {"macro.placements": placements},
        (),
        step_id="macro_placement",
        commit_step_output=True,
        command_id=command,
    )


def _files(ws, bundle):
    return {
        path: path.read_bytes()
        for path in (
            bundle,
            *bundle.parent.glob("*.def.gz"),
            *bundle.parent.glob("*.png"),
            Path(ws.directory) / "home/params.toml",
            Path(ws.directory) / "home/flow.json",
            Path(ws.config["macro_location"]),
        )
        if path.is_file()
    }


def test_commit_reopen_retry_and_stale_revision(published):
    from chipcompiler.tools.ecc.macro_placement import apply_manual_placements

    ws, rev, bundle, db_type = published
    original = bundle.read_bytes()
    committed = _commit(ws, rev)
    assert bundle.read_bytes() != original
    db = db_type.open_binary(bundle)
    for name, x, y, orientation in [("U0", 107175, 3624, "W"), ("U1", 1306217, 6217, "FE")]:
        row = db.netlist.find_instance(name)
        assert (row["origin"].x, row["origin"].y) == (x, y)
        assert (row["orient"].name, row["status"].name) == (orientation, "FIXED")
    layout = gzip.decompress(next(bundle.parent.glob("*.def.gz")).read_bytes())
    assert b"FIXED ( 1306217 6217 ) FE" in layout
    assert parse_macro_location_tcl(committed.config["macro_location"].read_text()) == PLACEMENTS
    macro = committed.flow.get_step("macro_placement")
    post = committed.flow.get_step("post_floorplan")
    assert macro is not None and macro["state"] == "Success"
    assert post is not None and post["state"] == "Unstart"
    assert read_engineering_snapshot(committed)["workspaceRevision"] == rev + 1
    published_files = _files(ws, bundle)
    assert read_engineering_snapshot(_commit(ws, rev))["workspaceRevision"] == rev + 1
    assert (
        read_engineering_snapshot(_commit(ws, rev + 1, command="same"))["workspaceRevision"]
        == rev + 1
    )
    with pytest.raises(WorkspaceLifecycleError, match="Revision"):
        _commit(ws, rev, command="stale")
    assert _files(ws, bundle) == published_files
    # Repair a legacy workspace where only Tcl and parameters were committed.
    bundle.write_bytes(original)
    repaired = _commit(ws, rev + 1, command="repair")
    assert read_engineering_snapshot(repaired)["workspaceRevision"] == rev + 2
    apply_manual_placements(db_type.open_binary(bundle), PLACEMENTS, verify_only=True)
    with pytest.raises(WorkspaceLifecycleError, match="Removing fixed macros"):
        _commit(ws, rev + 2, [], "remove")
    apply_manual_placements(db_type.open_binary(bundle), PLACEMENTS, verify_only=True)


def test_failure_after_snapshot_publication_restores_all_artifacts(published, monkeypatch):
    ws, rev, bundle, _ = published
    bundle.with_name("thumbnail.png").write_bytes(b"original")
    before = _files(ws, bundle)

    def fail(*args):
        assert bundle.read_bytes() != before[bundle]
        raise OSError("injected invalidation failure")

    monkeypatch.setattr(configuration, "invalidate_after", fail)
    monkeypatch.setattr("chipcompiler.tools.chip_viewer.render_thumbnail", lambda *_: False)
    with pytest.raises(OSError, match="injected"):
        _commit(ws, rev)
    assert _files(ws, bundle) == before
    assert read_engineering_snapshot(ws)["workspaceRevision"] == rev


def test_rejected_macro_batches_leave_previous_publication_intact(published):
    ws, rev, bundle, db_type = published
    before = _files(ws, bundle)
    for patch, reason in [
        ({"instance": "unknown"}, "Unknown macro"),
        ({"x": 2000}, "outside placement area"),
        ({"x": 107.175, "y": 3.624}, "overlaps"),
    ]:
        with pytest.raises(WorkspaceLifecycleError, match=reason):
            _commit(ws, rev, [PLACEMENTS[0], {**PLACEMENTS[1], **patch}])
        assert _files(ws, bundle) == before
    with pytest.raises(WorkspaceLifecycleError, match="Missing placement"):
        _commit(ws, rev, PLACEMENTS[:1])
    db = db_type.open_binary(bundle)
    assert db.netlist.find_instance("U0")["origin"].x == 3000
    assert _files(ws, bundle) == before


def _window_commit(root, rev, command, x, *, crash=False):
    import os
    from types import SimpleNamespace

    if crash:
        configuration.invalidate_after = lambda *_: os._exit(42)
    try:
        _commit(
            SimpleNamespace(directory=root),
            rev,
            [{**PLACEMENTS[0], "x": x}, PLACEMENTS[1]],
            command,
        )
    except WorkspaceLifecycleError as exc:
        if exc.code == "revision_conflict":
            raise SystemExit(17) from exc
        raise


def test_crash_recovery_and_competing_writers(published):
    import multiprocessing

    from chipcompiler.data.workspace.transaction import recover_workspace_file_transaction
    from chipcompiler.tools.ecc.macro_placement import apply_manual_placements

    ws, rev, bundle, db_type = published
    before = _files(ws, bundle)
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_window_commit, args=(ws.directory, rev, "crash", 88), kwargs={"crash": True}
    )
    crash.start()
    crash.join(60)
    assert crash.exitcode == 42
    assert bundle.read_bytes() != before[bundle]
    recover_workspace_file_transaction(ws.directory)
    assert _files(ws, bundle) == before
    assert read_engineering_snapshot(ws)["workspaceRevision"] == rev

    windows = [
        context.Process(target=_window_commit, args=(ws.directory, rev, f"edit-{x}", x))
        for x in (100, 200)
    ]
    for window in windows:
        window.start()
    for window in windows:
        window.join(60)
    codes = [window.exitcode for window in windows]
    assert codes in ([0, 17], [17, 0])
    winner = (100, 200)[codes.index(0)]
    tcl = parse_macro_location_tcl(ws.config["macro_location"].read_text())
    assert tcl[0]["x"] == winner
    apply_manual_placements(db_type.open_binary(bundle), tcl, verify_only=True)
    assert read_engineering_snapshot(ws)["workspaceRevision"] == rev + 1


@pytest.mark.parametrize("tool", ["ecc", "dreamplace"])
def test_all_orientations_and_live_manual_placement(published, monkeypatch, tool):
    from chipcompiler.tools.ecc import runner as ecc_runner
    from chipcompiler.tools.ecc.builder import build_step, build_step_space
    from chipcompiler.tools.ecc.eccdb_module import EccDbModule
    from chipcompiler.tools.ecc.macro_placement import apply_manual_placements
    from chipcompiler.tools.ecc_dreamplace import runner as dreamplace_runner

    runner = ecc_runner if tool == "ecc" else dreamplace_runner

    ws, rev, bundle, db_type = published
    for tcl, native in zip(
        ("R0", "R90", "R180", "R270", "MY", "MX", "MY90", "MX90"),
        ("N", "W", "S", "E", "FN", "FS", "FE", "FW"),
        strict=True,
    ):
        db = db_type.open_binary(bundle)
        apply_manual_placements(db, [{**PLACEMENTS[0], "orientation": tcl}, PLACEMENTS[1]])
        assert db.netlist.find_instance("U0")["orient"].name == native

    module = EccDbModule(db_type.open_binary(bundle))
    committed = _commit(ws, rev)
    step = build_step(committed, "macro_placement", None, None, tool=tool)
    build_step_space(step)
    monkeypatch.setattr("chipcompiler.tools.ecc.snapshot.render_thumbnail", lambda *_: False)
    # Valid Tcl from a previous run must not override the user's placements.
    committed.parameters.data["macro"]["manual_placement"] = True
    handoff = committed.config["macro_location"]
    handoff.write_text("placeInstance U0 3 4 R0\nplaceInstance U1 11 8 R0\n")
    assert runner.run_macro_placement(committed, step, module)
    assert parse_macro_location_tcl(handoff.read_text()) == PLACEMENTS
    apply_manual_placements(db_type.open_binary(step.output.db), PLACEMENTS, verify_only=True)


def test_ics55_pll_survives_real_post_floorplan(published, tmp_path, monkeypatch):
    """Exercise the native consumer when the optional product PDK is checked out."""
    import json
    import os

    from chipcompiler.data.pdk import PDK_ICS55
    from chipcompiler.tools.ecc import runner
    from chipcompiler.tools.ecc.builder import build_step, build_step_space
    from chipcompiler.tools.ecc.eccdb_module import EccDbModule
    from chipcompiler.tools.ecc.macro_placement import apply_manual_placements

    pdk = PDK_ICS55().root
    assert pdk is not None
    lefs = [
        pdk / "prtech/techLEF/N551P6M_ecos.lef",
        pdk / "IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/lef/ICsprout55_9TSVT_basic.lef",
        pdk / "IP/PLL/ics55_ecos_pll/lef/PLL_TOP.lef",
    ]
    config_path = (
        Path(__file__).resolve().parents[2]
        / "chipcompiler/thirdparty/ecc-tools"
        / "test/fixtures/gcd/v2/config/floorplan_ecc.json"
    )
    if not all(path.is_file() for path in [*lefs, config_path]):
        pytest.skip("requires ICS55 PLL and native iFP fixtures")
    monkeypatch.chdir(tmp_path)
    if not os.environ.get("ECOS_CHIP_VIEWER_BIN"):
        # A standalone ECC install need not have a compatible Studio renderer.
        monkeypatch.setattr("chipcompiler.tools.ecc.snapshot.render_thumbnail", lambda *_: False)
    ws, rev, bundle, db_type = published
    design = tmp_path / "pll.def"
    design.write_text("""VERSION 5.8 ;
DESIGN gcd ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 400000 400000 ) ;
COMPONENTS 1 ;
 - U_PLL PLL_TOP + PLACED ( 15000 18000 ) N ;
END COMPONENTS
END DESIGN
""")
    db = db_type.open_lef_def(lefs, design)
    db.write_binary(bundle)
    db.write_def(next(bundle.parent.glob("*.def.gz")))
    thumbnail = bundle.with_name("thumbnail.png")
    if os.environ.get("ECOS_CHIP_VIEWER_BIN"):
        thumbnail.write_bytes(b"old")
    placements = [{"instance": "U_PLL", "x": 47.125, "y": 43.235, "orientation": "R90"}]
    committed = _commit(ws, rev, placements)
    if os.environ.get("ECOS_CHIP_VIEWER_BIN"):
        assert thumbnail.read_bytes().startswith(b"\x89PNG")
    committed.parameters.data["run_analysis"] = False
    config = json.loads(config_path.read_text())
    config["die_builder"].update(
        mode="die_size", die_size={"width_micron": 400, "height_micron": 400}
    )
    config["ifp"]["thread_number"] = 2
    committed.config["floorplan"].write_text(json.dumps(config))
    step = build_step(committed, "post_floorplan", None, None, bundle)
    build_step_space(step)
    reopened = db_type.open_binary(bundle)
    apply_manual_placements(reopened, placements, verify_only=True)
    assert runner.run_post_floorplan(committed, step, EccDbModule(reopened))
    output = db_type.open_binary(step.output.db)
    macro = output.netlist.find_instance("U_PLL")
    assert (macro["origin"].x, macro["origin"].y) == (47125, 43235)
    assert (macro["orient"].name, macro["status"].name) == ("W", "FIXED")
