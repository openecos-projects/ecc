import gzip
import json
from functools import partial
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.engine.workspace.edit import engine, mutate, query, worker
from chipcompiler.engine.workspace.edit.legacy import LegacyGeometry
from chipcompiler.engine.workspace.edit.patch import validate_patch
from chipcompiler.engine.workspace.edit.worker import run_worker
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    read_committed_workspace,
)

WIRE = {"op": "add_wire", "domain": "pdn", "net": "VDD", "layer": "M2", "points": [[0, 0], [0, 2]]}
PATCH = {"schema_version": 1, "units": "um", "ops": [WIRE]}
REMOVE_VIA = {"op": "remove_via", "domain": "pdn", "target": {"shape_id": 0}}
UNKNOWN_MANIFESTS = [
    None,
    b"\xff",
    b"step=routing\n",
    b"schema_version=4\n",
    b"schema_version=1\nschema_version=2\n",
]


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_native_wrappers():
    module = LegacyGeometry(Mock(spec=["layout_edit_apply", "layout_edit_inspect"]))
    module.ecc.layout_edit_inspect.return_value = '{"dbu_per_micron":2000}'
    module.ecc.layout_edit_apply.return_value = '{"ok":true}'
    assert module.layout_edit_inspect() == {"dbu_per_micron": 2000}
    assert module.layout_edit_apply(PATCH, dry_run=True) == {"ok": True}
    module.ecc.layout_edit_apply.assert_called_once_with(
        json.dumps(PATCH), dry_run=True, snap_to_grid=True
    )


@pytest.fixture
def source_manifest(edit_workspace, content):
    output = next(edit_workspace.glob("*/output/gcd_routing.def.gz")).parent
    manifest = output / "geometry/geometry.manifest"
    if content is None:
        manifest.unlink()
    else:
        manifest.write_bytes(content)
    return manifest


@pytest.mark.parametrize("content", UNKNOWN_MANIFESTS)
def test_unknown_schema_rejects_any_shape_id_before_edit(
    edit_workspace, monkeypatch, source_manifest
):
    before = files(edit_workspace)
    native = Mock()
    monkeypatch.setattr(worker, "ECCToolsModule", native)
    patch = {**PATCH, "ops": [WIRE, REMOVE_VIA]}
    for call, action in [(query, "verify"), (mutate, "apply")]:
        with pytest.raises(WorkspaceLifecycleError, match="shape_id") as error:
            call(edit_workspace, "routing", action=action, patch=patch)
        assert error.value.code == "geometry_schema_unknown"
    native.assert_not_called()
    assert files(edit_workspace) == before


@pytest.mark.parametrize(
    "content,op,expected",
    [
        (b"schema_version=1\n", REMOVE_VIA, 1),
        (b"schema_version=2\n", REMOVE_VIA, 2),
        *((content, WIRE, 2) for content in UNKNOWN_MANIFESTS),
    ],
)
def test_edit_uses_source_schema_for_shape_ids_and_export(
    edit_workspace, monkeypatch, source_manifest, op, expected
):
    patch = {**PATCH, "ops": [op]}

    native = Mock(
        spec=[
            "layout_edit_apply",
            "layout_edit_inspect",
            "def_save",
            "thumbnail_save",
            "geometry_snapshot_save",
            "db_init",
            "tech_lef_init",
            "lef_init",
            "def_init",
        ]
    )
    module = LegacyGeometry(native)
    native.layout_edit_inspect.return_value = '{"dbu_per_micron":2000}'
    native.layout_edit_apply.return_value = '{"ok":true}'
    native.def_save.side_effect = lambda def_name: def_name.write_bytes(gzip.compress(b"edited"))
    native.thumbnail_save.side_effect = lambda path: path.write_bytes(b"preview")

    def save(output_dir, *, schema_version, **kwargs):
        output_dir.mkdir()
        (output_dir / "geometry.manifest").write_text(f"schema_version={schema_version}\n")
        return True

    native.geometry_snapshot_save.side_effect = save
    monkeypatch.setattr(worker, "ECCToolsModule", lambda: module)
    assert query(edit_workspace, "routing", action="verify", patch=patch)["ok"]
    native.geometry_snapshot_save.assert_not_called()
    mutate(edit_workspace, "routing", action="apply", patch=patch)
    assert source_manifest.read_text() == f"schema_version={expected}\n"
    mutate(edit_workspace, "routing", action="reset")
    assert source_manifest.read_text() == f"schema_version={expected}\n"
    assert [
        (json.loads(call.args[0])["schema_version"], call.kwargs)
        for call in native.layout_edit_apply.call_args_list
    ] == [
        (1, {"dry_run": dry_run, "snap_to_grid": True, "geometry_schema_version": expected})
        for dry_run in (True, False)
    ]


@pytest.mark.parametrize("op", [WIRE, REMOVE_VIA])
def test_legacy_binding_rejects_instanced_edits(op):
    module = LegacyGeometry(Mock(spec=["layout_edit_apply", "layout_edit_inspect"]))
    module.ecc.layout_edit_apply = lambda patch, dry_run, snap_to_grid: '{"ok":true}'
    patch = {**PATCH, "ops": [op]}
    assert module.layout_edit_apply(patch, geometry_schema_version=1) == {"ok": True}
    with pytest.raises(ValueError, match="ecc_py.*geometry_schema_version=2"):
        module.layout_edit_apply(patch, geometry_schema_version=2)


def test_v2_edit_rejects_downgraded_export_before_publication(edit_workspace, monkeypatch):
    def save(self, directory, *, schema_version, thumbnail_path, clock_tree_stage):
        directory.mkdir()
        (directory / "geometry.manifest").write_text("schema_version=1\n")
        thumbnail_path.write_bytes(b"preview")
        return True

    monkeypatch.setattr(worker.ECCToolsModule, "geometry_snapshot_save", save)
    before = files(edit_workspace)
    with pytest.raises(OSError, match="schema_version=2"):
        mutate(edit_workspace, "routing", action="apply", patch=PATCH)
    assert files(edit_workspace) == before


def test_atomic_edit_reset(edit_workspace):
    root = edit_workspace
    output = next(root.glob("*/output/gcd_routing.def.gz"))
    backup = output.with_name("gcd_routing.pre_edit.def.gz")
    before = files(root)
    verify = query(root, "routing", action="verify", patch=PATCH)
    assert verify["ok"] and verify["dry_run"]
    assert before == files(root)
    for step, patch, code in [
        ("pre_floorplan", PATCH, "step_not_editable_with_edit"),
        ("macro_placement", PATCH, "step_not_editable_with_edit"),
        (
            "post_floorplan",
            {**PATCH, "ops": [{**WIRE, "domain": "net"}]},
            "domain_not_allowed_for_step",
        ),
        ("routing", {**PATCH, "ops": [{**WIRE, "net": "missing"}]}, "target_not_found"),
        ("routing", {**PATCH, "units": "dbu", "dbu_per_micron": 123}, "dbu_mismatch"),
    ]:
        with pytest.raises(WorkspaceLifecycleError) as error:
            mutate(root, step, action="apply", patch=patch)
        assert error.value.code == code
        assert before == files(root)
    apply_once = partial(
        mutate,
        root,
        "routing",
        action="apply",
        patch=PATCH,
        expected_revision=1,
        command_id="first",
    )
    first = apply_once()
    assert first == apply_once()
    assert first["workspace_revision"] == 2
    original = before[output.relative_to(root)]
    assert backup.read_bytes() == original
    assert gzip.decompress(output.read_bytes()) == b"original edit"
    manifest = Path(first["geometry_manifest_path"])
    assert manifest.read_bytes() == b"schema_version=2\ndesign=original edit"
    states = {
        s["name"]: s["state"] for s in json.loads((root / "home/flow.json").read_bytes())["steps"]
    }
    assert (states["routing"], states["filler"]) == ("Success", "Unstart")
    mutate(root, "routing", action="apply", patch={**PATCH, "units": "dbu"})
    history = json.loads(Path(first["edit_json_path"]).read_text())
    assert history["ops"] == [{**WIRE, "points": [[0, 0], [0, 4000]]}, WIRE]
    assert backup.read_bytes() == original
    assert Path(first["edit_tcl_path"]).read_text().count("exec ecc edit pdn add-wire") == 2
    reset_once = partial(
        mutate, root, "routing", action="reset", command_id="reset", expected_revision=3
    )
    result = reset_once()
    assert result == reset_once()
    assert result["workspace_revision"] == 4
    assert (
        output.read_bytes() == original
        and manifest.read_bytes() == b"schema_version=2\ndesign=original"
    )
    assert all(
        not path.exists()
        for path in (backup, Path(first["edit_json_path"]), Path(first["edit_tcl_path"]))
    )


def test_filler_edit_invalidates_gds_and_metadata(edit_workspace):
    output = next(edit_workspace.glob("*/output/gcd_filler.def.gz")).parent
    files = [
        output / name
        for name in ("gcd_filler.gds", "gcd_filler.merge.json", "gcd_filler.gds.provenance.json")
    ]
    customer_files = [
        output / name
        for name in (
            "customer.gds",
            "customer_filler.gds",
            "customer.merge.json",
            "customer_filler.merge.json",
            "customer_filler.gds.provenance.json",
            "customer.gds.provenance.json",
        )
    ]
    for path in customer_files:
        path.write_bytes(b"keep")
    for path in files:
        path.write_bytes(b"stale")
    mutate(edit_workspace, "filler", action="apply", patch=PATCH)
    assert not any(path.exists() for path in files)
    assert all(path.read_bytes() == b"keep" for path in customer_files)


def test_failure_after_publication_rolls_back(edit_workspace, monkeypatch):
    root = edit_workspace
    before = files(root)

    def fail(*args, **kwargs):
        raise OSError("snapshot write failed")

    monkeypatch.setattr(engine, "refresh_engineering_snapshot", fail)
    with pytest.raises(OSError, match="snapshot write failed"):
        mutate(root, "routing", action="apply", patch=PATCH)
    assert files(root) == before


@pytest.mark.parametrize(
    "patch",
    [
        {**PATCH, "schema_version": True},
        {**PATCH, "units": "mm"},
        {**PATCH, "step": "filler"},
        *(
            {**PATCH, "ops": [{**WIRE, **fields}]}
            for fields in [
                {"op": "split"},
                {"domain": "clock"},
                {"points": [[0, 0], [2, 3]]},
                {"status": "unknown"},
                {"shape": "unknown"},
                {"width": -1},
            ]
        ),
    ],
)
def test_invalid_patch(patch):
    with pytest.raises(ValueError):
        validate_patch(patch, "routing")


def test_native_worker_round_trip(edit_workspace, tmp_path, monkeypatch):
    """Exercise the installed C++ bindings in fresh processes when available."""
    monkeypatch.setattr(worker, "run_worker", run_worker)
    # Use a physical input fixture with routing layers and real macro geometry.
    fixture = Path(__file__).resolve().parents[1] / "tools/ecc/fixtures/io_pad"
    workspace = read_committed_workspace(edit_workspace)
    config = workspace.config["db"]
    db = json.loads(config.read_bytes())
    db["INPUT"].update(
        tech_lef_path=str(fixture / "tech.lef"), lef_paths=[str(fixture / "cells.lef")]
    )
    config.write_text(json.dumps(db))
    output = next(edit_workspace.glob("*/output/gcd_routing.def.gz"))
    original = gzip.compress(b"""VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN gcd ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 100000 100000 ) ;
ROW row SC9T_site 0 0 N DO 100 BY 1 STEP 1000 0 ;
COMPONENTS 1 ;
- pad PAD_VDD + FIXED ( 0 0 ) N ;
END COMPONENTS
SPECIALNETS 1 ;
- VDD ( pad VDD ) + USE POWER ;
END SPECIALNETS
END DESIGN
""")
    output.write_bytes(original)
    ecc_py = import_module("ecc_tools_bin.ecc_py")

    if hasattr(ecc_py, "eccdb"):
        before = files(edit_workspace)
        with pytest.raises(RuntimeError, match="require the legacy geometry backend"):
            query(edit_workspace, "routing")
        assert files(edit_workspace) == before
        bundle = output.with_name("design.edb")
        ecc_py.eccdb.Database.create_empty().write_binary(bundle)
        before = files(edit_workspace)
        with pytest.raises(RuntimeError, match="dbu_per_micron"):
            mutate(edit_workspace, "routing", action="apply", patch=PATCH)
        assert files(edit_workspace) == before
        return
    # Exercise the v1 round trip even on installations predating versioned bindings.
    (output.parent / "geometry/geometry.manifest").write_text("schema_version=1\n")
    try:
        design = query(edit_workspace, "routing")
    except RuntimeError as exc:
        if "has no attribute 'layout_edit_inspect'" in str(exc):
            pytest.skip("Installed ecc_py predates the Track 1 layout edit bindings")
        raise
    assert design["dbu_per_micron"] == 1000
    patch = {**PATCH, "ops": [{**WIRE, "layer": "MET3", "points": [[20, 20], [40, 20]]}]}
    before = files(edit_workspace)
    assert query(edit_workspace, "routing", patch=patch, action="verify")["ok"]
    assert files(edit_workspace) == before
    result = mutate(edit_workspace, "routing", patch=patch, action="apply")
    assert result["applied_count"] == 1
    assert Path(result["geometry_manifest_path"]).is_file()
    routed = gzip.decompress(output.read_bytes())
    assert b"+ FIXED MET3" in routed
    reloaded = query(edit_workspace, "routing")
    vdd = next(net for net in reloaded["pdn_nets"] if net["name"] == "VDD")
    assert vdd["wire_count"] == 1
    mutate(edit_workspace, "routing", action="reset")
    assert output.read_bytes() == original


def test_incomplete_output_and_retry_conflict(edit_workspace):
    root = edit_workspace
    mutate(root, "filler", action="apply", patch=PATCH, command_id="id")
    with pytest.raises(WorkspaceLifecycleError) as conflict:
        mutate(root, "filler", action="reset", command_id="id")
    assert conflict.value.code == "idempotency_conflict"
    next(root.glob("*/output/gcd_routing.def.gz")).unlink()
    before = files(root)
    with pytest.raises(WorkspaceLifecycleError) as missing:
        mutate(root, "routing", action="apply", patch=PATCH)
    assert missing.value.code == "step_output_not_published"
    assert files(root) == before
    assert mutate(root, "routing", action="reset")["workspace_revision"] == 2


def test_late_failure_restores_existing_geometry(edit_workspace, monkeypatch):
    root = edit_workspace
    mutate(root, "routing", action="apply", patch=PATCH)
    before = files(root)

    def fail(*args):
        raise OSError("ledger write failed")

    monkeypatch.setattr(engine, "write_workspace_command", fail)
    with pytest.raises(OSError, match="ledger write failed"):
        mutate(root, "routing", action="reset", command_id="reset")
    assert files(root) == before
