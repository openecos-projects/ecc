"""Native route snapshot publication, including real worker and recovery paths."""

import gzip
import hashlib
import json
from functools import partial

import pytest

from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace.edit import routes, worker
from chipcompiler.engine.workspace.edit.worker import run_worker
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    read_committed_workspace,
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def route_database():
    native = pytest.importorskip("ecc_tools_bin.ecc_py")
    if not hasattr(native, "eccdb"):
        pytest.skip("requires ECCDB")
    return native.eccdb.Database


@pytest.fixture
def route_case(edit_workspace, tmp_path, monkeypatch, route_database):
    monkeypatch.setattr(worker, "run_worker", run_worker)
    workspace = read_committed_workspace(edit_workspace)
    current = read_engineering_snapshot(workspace)
    create_engineering_snapshot(
        workspace, workspace_id=current["workspaceId"], workspace_revision=1
    )
    lef = tmp_path / "route.lef"
    lef.write_text("""VERSION 5.8 ;
UNITS DATABASE MICRONS 1000 ; END UNITS
LAYER M1
 TYPE ROUTING ;
 DIRECTION HORIZONTAL ;
 PITCH 0.2 ;
 WIDTH 0.1 ;
END M1
MACRO BUF
 CLASS CORE ;
 ORIGIN 0 0 ;
 SIZE 1 BY 1 ;
END BUF
END LIBRARY
""")
    design = tmp_path / "route.def"

    def write(
        path,
        dx=0,
        name="gcd",
        protected=0,
        pdn=0,
        resize=0,
        die="( 0 0 ) ( 20000 20000 )",
        *,
        placed=False,
    ):
        component = "- u BUF + PLACED ( 12000 12000 ) N ;" if placed else ""
        design.write_text(f"""VERSION 5.8 ;
DESIGN {name} ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA {die} ;
COMPONENTS {int(placed)} ;
{component}
END COMPONENTS
NETS 2 ;
- signal + ROUTED M1 ( {1000 + dx} 1000 ) ( {4000 + dx + resize} 1000 ) ;
- protected + FIXED M1 ( {1000 + protected} 3000 ) ( {4000 + protected} 3000 ) ;
END NETS
SPECIALNETS 1 ;
- VDD + USE POWER + ROUTED M1 100 + SHAPE STRIPE ( {6000 + pdn} 1000 ) ( {8000 + pdn} 1000 ) ;
END SPECIALNETS
END DESIGN
""")
        route_database.open_lef_def([lef], design).write_binary(path, codec="none")

    def prepare(step="routing", **kwargs):
        layout = next(edit_workspace.glob(f"*/output/gcd_{step}.def.gz"))
        source = layout.parent / "design.edb"
        staged = layout.parents[1] / ".chip-viewer/layout-edit/commands/bridge-1/routes-7.edb"
        staged.parent.mkdir(parents=True, exist_ok=True)
        write(source, **{k: v for k, v in kwargs.items() if k in {"die", "placed"}})
        write(staged, **kwargs)
        request = dict(
            bridge_id="bridge-1",
            command_id=7,
            source_sha256=digest(source),
            staged_sha256=digest(staged),
        )
        publish = partial(
            routes.publish_routes,
            edit_workspace,
            step,
            request,
            command_id="bridge-1:7",
            expected_revision=1,
        )
        return publish, source, staged, layout, request

    return prepare


@pytest.mark.parametrize(
    ("step", "move"),
    [("routing", dict(dx=300)), ("post_floorplan", dict(pdn=500)), ("filler", dict(dx=200))],
)
def test_publish_route_snapshot(route_case, edit_workspace, step, move):
    publish, source, staged, layout, request = route_case(step, **move)
    receipt = publish()
    assert receipt["workspace_revision"] == 2
    assert receipt["sha256"] == digest(source)
    assert receipt["applied_count"] == 1
    assert b"ROUTED" in gzip.decompress(layout.read_bytes())
    flow = json.loads((edit_workspace / "home/flow.json").read_bytes())
    states = {row["name"]: row["state"] for row in flow["steps"]}
    assert states[step] == "Success"
    if step == "routing":
        assert states["filler"] == "Unstart"
    assert not (edit_workspace / f"config/edit_{step}.json").exists()
    snapshot = read_engineering_snapshot(read_committed_workspace(edit_workspace))
    assert snapshot["stalePredecessor"]["invalidatedStepIds"] == receipt["invalidated_steps"]
    assert next(s["state"] for s in snapshot["flow"]["steps"] if s["name"] == step) == "Success"
    staged.unlink()
    assert publish() == receipt
    request["command_id"] = 8
    with pytest.raises(WorkspaceLifecycleError, match="Workspace changed"):
        publish(command_id="bridge-1:8")


@pytest.mark.parametrize(
    ("step", "changes"),
    [
        ("routing", dict(name="foreign", dx=100)),
        ("routing", dict(protected=10)),
        ("routing", dict(resize=20)),
        ("post_floorplan", dict(dx=30)),
        ("filler", {}),
    ],
)
def test_reject_non_route_edits(route_case, step, changes):
    publish, source, _, layout, request = route_case(step, **changes)
    with pytest.raises(RuntimeError):
        publish()
    assert digest(source) == request["source_sha256"]
    assert gzip.decompress(layout.read_bytes()) == b"original"


def test_reject_untrusted_route_input(route_case):
    publish, source, staged, _, request = route_case(dx=30)
    request["bridge_id"] = "../bridge-1"
    with pytest.raises(ValueError, match="identity"):
        publish()
    request["bridge_id"] = "bridge-1"
    staged.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        publish()
    staged.unlink()
    staged.symlink_to(source)
    with pytest.raises(ValueError, match="Unsafe"):
        publish()
    staged.unlink()
    staged.write_bytes(b"changed")
    source.write_bytes(b"new")
    with pytest.raises(WorkspaceLifecycleError, match="Source snapshot changed"):
        publish()


def test_route_rollback(route_case, edit_workspace, monkeypatch):
    publish, source, _, layout, request = route_case(dx=40)
    before = {path: path.read_bytes() for path in (edit_workspace / "home").glob("*.json")}

    def fail(*_args):
        raise OSError("injected receipt failure")

    monkeypatch.setattr(routes, "write_workspace_command", fail)
    with pytest.raises(OSError, match="injected"):
        publish()
    assert digest(source) == request["source_sha256"]
    assert gzip.decompress(layout.read_bytes()) == b"original"
    assert {path: path.read_bytes() for path in (edit_workspace / "home").glob("*.json")} == before


def test_derived_workspace_keeps_parent_and_recovers_scratch(route_case, tmp_path):
    publish, source, _, _, request = route_case(dx=40)
    shared = tmp_path / "parent.edb"
    shared.hardlink_to(source)
    abandoned = source.parent / ".route-publish-crashed"
    abandoned.mkdir()
    (abandoned / ".ecc-route-stage").touch()
    (abandoned / "candidate.edb").write_bytes(b"truncated")
    unrelated = source.parent / ".route-publish-other"
    unrelated.mkdir()
    receipt = publish()
    assert not abandoned.exists()
    assert unrelated.exists()
    assert digest(shared) == request["source_sha256"]
    assert not source.samefile(shared)
    assert receipt["sha256"] == digest(source)


def test_route_cli_rejects_bad_request_and_busy_workspace(edit_workspace, monkeypatch, capsys):
    import fcntl
    import io
    import sys

    from test.cli.test_cli_edit import invoke

    def run(request, step="routing"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        return invoke(
            edit_workspace,
            "publish-routes",
            "--command-id",
            "bridge:1",
            "--expected-revision",
            "1",
            "--no-wait",
            step=step,
        )

    assert run({"path": "/tmp/foreign"}) == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == "layout_edit_failed"
    request = dict(bridge_id="bridge", command_id=1, source_sha256="a" * 64, staged_sha256="b" * 64)
    assert run(request, step="placement") == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == "step_not_editable_with_edit"
    with edit_workspace.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run(request) == 20
        assert json.loads(capsys.readouterr().out)[0]["error"] == "workspace_busy"


@pytest.mark.parametrize("dx", [-951, 5000, 22000])
def test_reject_invalid_metal_without_committing(edit_workspace, route_case, dx):
    publish, source, _, layout, request = route_case("routing", dx=dx)
    before = (digest(source), digest(layout), digest(edit_workspace / "home/flow.json"))
    with pytest.raises(RuntimeError, match="DIEAREA|short another net"):
        publish()
    assert (digest(source), digest(layout), digest(edit_workspace / "home/flow.json")) == before
    assert (
        read_engineering_snapshot(read_committed_workspace(edit_workspace))["workspaceRevision"]
        == 1
    )


def test_metal_touching_die_boundary_is_allowed(route_case):
    publish, *_ = route_case("routing", dx=-950)
    assert publish()["workspace_revision"] == 2


def test_history_repeated_publish_undo_and_reset(route_case, edit_workspace):
    from chipcompiler.engine.workspace.edit import history_text, mutate, query

    publish, source, staged, _, request = route_case(dx=300)
    original = source.read_bytes()
    folder = source.parents[1]
    report = folder / "report/routing.rpt"
    heatmap = folder / "feature/congestion_map/layout.csv"
    for path in [report, heatmap]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old")
    first = publish()
    assert not report.exists() and not heatmap.exists()
    assert (folder / "route-stale-report-1/routing.rpt").read_text() == "old"
    report.write_text("new")
    second = staged.with_name("routes-8.edb")
    second.write_bytes(original)
    req = {
        **request,
        "command_id": 8,
        "source_sha256": digest(source),
        "staged_sha256": digest(second),
    }
    routes.publish_routes(
        edit_workspace, "routing", req, command_id="bridge-1:8", expected_revision=2
    )
    snapshot = read_engineering_snapshot(read_committed_workspace(edit_workspace))
    assert (folder / "route-stale-report-1/routing.rpt").read_text() == "old"
    assert (folder / "route-stale-report-2/routing.rpt").read_text() == "new"
    assert snapshot["workspaceRevision"] == 3
    assert snapshot["stalePredecessor"]["workspaceRevision"] == 1
    assert (
        json.loads((edit_workspace / "home/engineering-snapshot.stale.json").read_text())[
            "workspaceRevision"
        ]
        == 1
    )
    history = json.loads(history_text(edit_workspace, "routing", "json"))
    assert [op["revision"] for op in history["ops"]] == [1, 2]
    assert query(edit_workspace, "routing")["sha256"] == digest(source)
    with pytest.raises(WorkspaceLifecycleError, match="Expected revision"):
        mutate(edit_workspace, "routing", action="undo", expected_revision=2)
    undo = partial(
        mutate, edit_workspace, "routing", action="undo", command_id="undo-1", expected_revision=3
    )
    assert undo()["workspace_revision"] == 4
    assert undo()["workspace_revision"] == 4
    assert digest(source) == first["sha256"]
    assert (
        mutate(edit_workspace, "routing", action="reset", expected_revision=4)["workspace_revision"]
        == 5
    )
    assert source.read_bytes() == original
    assert not json.loads(history_text(edit_workspace, "routing", "json"))["ops"]
    assert not list(source.parent.glob("route-before-*"))


def test_restore_requires_intact_checkpoint(route_case, edit_workspace):
    from chipcompiler.engine.workspace.edit import mutate

    publish, source, *_ = route_case(dx=100)
    receipt = publish()
    source.with_name("route-before-1.edb").write_bytes(b"replaced")
    with pytest.raises(ValueError, match="digest"):
        mutate(edit_workspace, "routing", action="reset", expected_revision=2)
    assert digest(source) == receipt["sha256"]


def test_reject_zero_revision(route_case):
    _, _, _, _, request = route_case(dx=100)
    with pytest.raises(ValueError, match="revision"):
        routes._check_request(request, "bridge-1:7", 0)


def test_restore_revalidates_checkpoint_content(route_case, edit_workspace):
    from chipcompiler.engine.workspace.edit import mutate

    publish, source, staged, _, request = route_case(dx=100)
    original = source.read_bytes()
    receipt = publish()
    checkpoint = source.with_name("route-before-1.edb")
    # A valid EDB with a different design and a matching ledger hash must fail.
    checkpoint.write_bytes(original.replace(b"gcd", b"bad"))
    ledger = source.with_name("route-history.json")
    history = json.loads(ledger.read_text())
    history["ops"][0]["before"] = digest(checkpoint)
    ledger.write_text(json.dumps(history))
    with pytest.raises(RuntimeError):
        mutate(edit_workspace, "routing", action="reset", expected_revision=2)
    assert digest(source) == receipt["sha256"]


def test_batch_compares_final_positions(route_case):
    publish, *_ = route_case(dx=5000, pdn=5000)
    assert publish()["applied_count"] == 2


def test_batch_rejects_new_overlap_between_two_moves(route_case):
    publish, source, _, _, request = route_case(dx=3000, pdn=-1000)
    with pytest.raises(RuntimeError, match="short another net"):
        publish()
    assert digest(source) == request["source_sha256"]


def test_route_cannot_cross_concave_die_notch(route_case):
    die = (
        "( -2000 -2000 ) ( 9000 -2000 ) ( 9000 20000 ) ( 8500 20000 ) "
        "( 8500 0 ) ( 8200 0 ) ( 8200 20000 ) ( -2000 20000 )"
    )
    publish, *_ = route_case(pdn=700, die=die)
    with pytest.raises(RuntimeError, match="DIEAREA"):
        publish()


def test_route_edit_retires_workspace_qor(route_case, edit_workspace):
    from chipcompiler.engine.workspace.edit import mutate

    publish, *_ = route_case(dx=300)
    report = edit_workspace / "home/qor_report.json"
    report.write_text('{"qor_score": 95}')
    publish()
    assert not report.exists()
    assert (report.parent / "route-stale-qor-1.json").read_text() == '{"qor_score": 95}'
    report.write_text('{"qor_score": 87}')
    mutate(edit_workspace, "routing", action="undo", expected_revision=2)
    assert not report.exists()
    assert (report.parent / "route-stale-qor-2.json").read_text() == '{"qor_score": 87}'


@pytest.fixture
def filler_gds(route_case, edit_workspace, tmp_path, monkeypatch, route_database):
    import klayout.db as db

    from chipcompiler.engine.workspace.edit import engine

    publish, source, _, _, _ = route_case("filler", dx=300, placed=True)
    workspace = read_committed_workspace(edit_workspace)
    workspace.pdk.mapping_file = tmp_path / "layer.map"
    assert workspace.pdk.mapping_file is not None
    workspace.pdk.mapping_file.write_text("M1 drawing 31 1\n")
    library = db.Layout()
    library.create_cell("BUF").shapes(library.layer(32, 1)).insert(db.Box(10, 10, 300, 300))
    workspace.pdk.gds = [tmp_path / "cells.gds"]
    library.write(str(workspace.pdk.gds[0]))

    def read_with_gds(path):
        loaded = read_committed_workspace(path)
        loaded.pdk = workspace.pdk
        return loaded

    monkeypatch.setattr(routes, "read_committed_workspace", read_with_gds)
    monkeypatch.setattr(engine, "read_committed_workspace", read_with_gds)
    gds = source.with_name("gcd_filler.gds")
    route_database.open_binary(source).write_gds(gds, workspace.pdk.mapping_file, workspace.pdk.gds)
    return publish, source, gds, workspace


def test_filler_gds_follows_route_edit_and_undo(filler_gds, edit_workspace):
    import klayout.db as db

    from chipcompiler.engine.workspace.edit import mutate
    from chipcompiler.tools.ecc.lec_gates import latest_pnr_output

    publish, _, gds, workspace = filler_gds

    def metal_start():
        assert latest_pnr_output(workspace, ".gds") == gds
        layout = db.Layout()
        layout.read(str(gds))
        assert layout.cell("BUF") is not None
        shapes = layout.top_cell().shapes(layout.layer(31, 1))
        return min(shape.bbox().left for shape in shapes.each() if shape.bbox().center().y == 1000)

    before = metal_start()
    metadata = (gds.with_suffix(".merge.json"), gds.with_suffix(".gds.provenance.json"))
    other = gds.with_name("customer_filler.gds.provenance.json")
    other.write_bytes(b"keep")
    for path in metadata:
        path.write_bytes(b"old")
    publish()
    assert all(not path.exists() for path in metadata)
    assert other.read_bytes() == b"keep"
    assert metal_start() == before + 300
    for path in metadata:
        path.write_bytes(b"new")
    mutate(edit_workspace, "filler", action="undo", expected_revision=2)
    assert all(not path.exists() for path in metadata)
    assert other.read_bytes() == b"keep"
    assert metal_start() == before


@pytest.mark.parametrize("failure", ["missing_library", "receipt"])
def test_failed_filler_edit_preserves_gds_and_qor(filler_gds, edit_workspace, monkeypatch, failure):
    publish, source, gds, workspace = filler_gds
    report = edit_workspace / "home/qor_report.json"
    report.write_text('{"qor_score": 92}')
    provenance = gds.with_suffix(".gds.provenance.json")
    provenance.write_bytes(b"old")
    merge = gds.with_suffix(".merge.json")
    merge.write_bytes(b"merge")
    before = {path: digest(path) for path in (source, gds, report, provenance, merge)}
    if failure == "missing_library":
        workspace.pdk.gds[0].unlink()
        with pytest.raises(RuntimeError, match="Missing PDK GDS library"):
            publish()
    else:

        def fail(*_):
            assert digest(gds) != before[gds]
            assert not provenance.exists() and not merge.exists()
            assert not report.exists()
            raise OSError("injected receipt failure")

        monkeypatch.setattr(routes, "write_workspace_command", fail)
        with pytest.raises(OSError, match="injected"):
            publish()
    assert {path: digest(path) for path in before} == before
    assert not (report.parent / "route-stale-qor-1.json").exists()
    assert not source.with_name("route-history.json").exists()


@pytest.mark.parametrize("available", [True, False])
def test_filler_edit_cannot_downgrade_merged_master(filler_gds, available):
    import klayout.db as db

    publish, source, gds, workspace = filler_gds
    if available:
        library = db.Layout()
        library.create_cell("OTHER")
        library.write(str(workspace.pdk.gds[0]))
    else:
        workspace.pdk.gds = []
        workspace.pdk.lefs = []
    before = digest(source), digest(gds)
    with pytest.raises(RuntimeError, match="abstract"):
        publish()
    assert (digest(source), digest(gds)) == before


@pytest.mark.parametrize("legacy_merge", [False, True])
def test_filler_edit_checks_previous_master_geometry(filler_gds, legacy_merge, route_database):
    import klayout.db as db

    from chipcompiler.tools.ecc.gds_merge import merge_pdk_gds

    publish, source, gds, workspace = filler_gds
    route_database.open_binary(source).write_gds(gds, workspace.pdk.mapping_file, [])
    if legacy_merge:
        assert merge_pdk_gds(gds, workspace.pdk.gds).merged == ["BUF"]
    # Legacy exports can include unrelated top-level library cells.
    old = db.Layout()
    old.read(str(gds))
    old.create_cell("UNUSED")
    old.write(str(gds))
    workspace.pdk.gds = []
    workspace.pdk.lefs = []
    if legacy_merge:
        before = digest(source), digest(gds)
        with pytest.raises(RuntimeError, match="abstract"):
            publish()
        assert (digest(source), digest(gds)) == before
        return

    publish()
    layout = db.Layout()
    layout.read(str(gds))
    assert layout.cell("Master_BUF") is not None


def test_filler_rejects_missing_reported_abstract(filler_gds, tmp_path, route_database):
    import klayout.db as db

    from chipcompiler.tools.ecc.route_snapshot import _export_filler_gds

    _, source, gds, workspace = filler_gds
    route_database.open_binary(source).write_gds(gds, workspace.pdk.mapping_file, [])

    class MissingCell:
        def write_gds(self, output, *_, **__):
            layout = db.Layout()
            layout.create_cell("gcd")
            layout.write(str(output))
            return {"abstract_masters": ["BUF"]}

    options = {
        "layer_map_path": str(workspace.pdk.mapping_file),
        "lib_gds_paths": [],
        "previous": str(gds),
    }
    with pytest.raises(ValueError, match="missing.*Master_BUF"):
        _export_filler_gds(MissingCell(), tmp_path / "missing.gds", options)


@pytest.mark.parametrize("action", ["append", "undo", "reset"])
def test_filler_edit_rejects_pdk_drift(filler_gds, edit_workspace, action):
    import klayout.db as db

    from chipcompiler.engine.workspace.edit import mutate

    publish, source, gds, workspace = filler_gds
    publish()
    ledger = source.with_name("route-history.json")
    checkpoint = source.with_name("route-before-1.edb")
    before = {path: digest(path) for path in (source, gds, ledger, checkpoint)}
    if action == "append":
        staged = source.parents[1] / ".chip-viewer/layout-edit/commands/bridge-1/routes-8.edb"
        staged.write_bytes(checkpoint.read_bytes())
        request = {
            "bridge_id": "bridge-1",
            "command_id": 8,
            "source_sha256": digest(source),
            "staged_sha256": digest(staged),
        }
        command = partial(
            routes.publish_routes,
            edit_workspace,
            "filler",
            request,
            command_id="bridge-1:8",
            expected_revision=2,
        )
    else:
        command = partial(mutate, edit_workspace, "filler", action=action, expected_revision=2)

    if action == "reset":
        workspace.pdk.mapping_file.write_text("M1 drawing 33 1\n")
    else:
        replacement = db.Layout()
        replacement.create_cell("BUF").shapes(replacement.layer(32, 1)).insert(
            db.Box(10, 10, 450, 450)
        )
        replacement.write(str(workspace.pdk.gds[0]))
    with pytest.raises(WorkspaceLifecycleError, match="Restore the original PDK"):
        command()
    assert {path: digest(path) for path in before} == before


def test_filler_pdk_digest_is_validated_and_optional_for_old_history(filler_gds, edit_workspace):
    from chipcompiler.engine.workspace.edit import mutate

    publish, source, gds, _ = filler_gds
    original = digest(gds)
    publish()
    ledger = source.with_name("route-history.json")
    history = json.loads(ledger.read_text())
    assert len(history["gds_pdk_sha256"]) == 64
    history["gds_pdk_sha256"] = "../foreign-file"
    ledger.write_text(json.dumps(history))
    with pytest.raises(ValueError, match="PDK fingerprint"):
        mutate(edit_workspace, "filler", action="undo", expected_revision=2)

    del history["gds_pdk_sha256"]
    ledger.write_text(json.dumps(history))
    mutate(edit_workspace, "filler", action="undo", expected_revision=2)
    assert digest(gds) == original


def test_filler_rejects_pdk_change_during_publication(filler_gds, monkeypatch):
    publish, source, gds, workspace = filler_gds
    before = digest(source), digest(gds)

    def run_and_replace_mapping(*args):
        result = run_worker(*args)
        workspace.pdk.mapping_file.write_text("M1 drawing 33 1\n")
        return result

    monkeypatch.setattr(worker, "run_worker", run_and_replace_mapping)
    with pytest.raises(WorkspaceLifecycleError, match="PDK changed during GDS export"):
        publish()
    assert (digest(source), digest(gds)) == before
    assert not source.with_name("route-history.json").exists()
