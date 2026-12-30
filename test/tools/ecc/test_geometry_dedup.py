"""Tests for immutable epoch geometry snapshot hardlink deduplication."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccOutput, EccStep, StepEnum, Workspace
from chipcompiler.data.flow.controls import geometry_snapshot_codec
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.tools.ecc.geometry_dedup import deduplicate_step_geometry
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from test.geometry_fixture import V2_FILES


@pytest.mark.parametrize("outcome", ["success", "failed", "incomplete", "disabled"])
def test_snapshot_pipeline_deduplicates_only_completed_exports(tmp_path, outcome):
    workspace = Workspace(directory=tmp_path)
    source = tmp_path / "input.edb"
    output = tmp_path / "output" / "design.edb"
    output.parent.mkdir()
    output.write_bytes(b"previous publication")
    step = EccStep(name=StepEnum.STA.value, output=EccOutput(db=output))
    step.input.db = source
    database_type().create_empty().write_binary(source, codec=geometry_snapshot_codec(workspace))
    module = EccDbModule()
    assert module.load_data(source)
    if outcome == "incomplete":
        source.write_bytes(source.read_bytes()[:12])
    module.save_data = Mock(wraps=module.save_data)
    if outcome in {"failed", "incomplete"}:
        module.save_data.return_value = False
    if outcome == "failed":
        module.loaded_from_bundle = Mock(return_value=False)

    published = save_eccdb_snapshot(workspace, step, module, reuse_inputs=outcome != "disabled")
    assert published == (outcome in {"success", "disabled"})
    assert module.save_data.call_count == int(outcome != "success")
    if published:
        assert database_type().open_binary(output).info() == module.eccdb_database.info()
        if outcome == "success":
            assert output.read_bytes() == source.read_bytes()
    else:
        assert output.read_bytes() == b"previous publication"


def _write_step_geometry(
    workspace_dir: Path,
    step_dir_name: str,
    epoch_id: str,
    *,
    blobs: dict[str, bytes],
    manifest: str = "schema_version=1\n",
) -> Path:
    geo_dir = workspace_dir / step_dir_name / "output" / "geometry"
    epoch_dir = geo_dir / "epochs" / epoch_id
    epoch_dir.mkdir(parents=True, exist_ok=True)
    (geo_dir / "geometry.manifest").write_text(manifest, encoding="utf-8")
    for name, payload in blobs.items():
        (epoch_dir / name).write_bytes(payload)
    return geo_dir


def test_deduplicates_identical_epoch_blobs_while_keeping_unique_files(tmp_path):
    shared_shapes = b"SHAPES" * 1024
    shared_payload = b"PAYLOAD" * 1024
    tiny_meta = b"meta-v1"

    geo_filler = _write_step_geometry(
        tmp_path,
        "12_filler_ecc",
        "1001",
        blobs={
            "geometry.shapes.bin": shared_shapes,
            "geometry.payload.bin": shared_payload,
            "geometry.owners.bin": b"OWNER_A" * 1024,
            "geometry.meta.bin": tiny_meta,
        },
        manifest="step=filler\n",
    )
    geo_drc = _write_step_geometry(
        tmp_path,
        "14_drc_ecc",
        "1002",
        blobs={
            "geometry.shapes.bin": shared_shapes,
            "geometry.payload.bin": shared_payload,
            "geometry.owners.bin": b"OWNER_B" * 1024,
            "geometry.drc.json": b'{"violations":[]}' * 512,
            "geometry.meta.bin": tiny_meta,
        },
        manifest="step=drc\n",
    )
    display_file = geo_drc / "display" / "geometry.nets.gdisplay"
    display_file.parent.mkdir(parents=True)
    display_file.write_bytes(b"DISPLAY" * 1024)

    saved = deduplicate_step_geometry(geo_drc, tmp_path)

    assert saved == len(shared_shapes) + len(shared_payload)
    assert (geo_drc / "epochs/1002/geometry.shapes.bin").stat().st_ino == (
        geo_filler / "epochs/1001/geometry.shapes.bin"
    ).stat().st_ino
    assert (geo_drc / "epochs/1002/geometry.payload.bin").stat().st_ino == (
        geo_filler / "epochs/1001/geometry.payload.bin"
    ).stat().st_ino
    # Different binary content keeps distinct inodes.
    assert (geo_drc / "epochs/1002/geometry.owners.bin").stat().st_ino != (
        geo_filler / "epochs/1001/geometry.owners.bin"
    ).stat().st_ino
    # Small metadata files (<4 KiB), manifests, and display overlays are untouched.
    assert (geo_drc / "epochs/1002/geometry.meta.bin").stat().st_ino != (
        geo_filler / "epochs/1001/geometry.meta.bin"
    ).stat().st_ino
    assert (geo_drc / "geometry.manifest").read_text(encoding="utf-8") == "step=drc\n"
    assert display_file.read_bytes() == b"DISPLAY" * 1024

    # Deleting one step keeps hardlinked data readable in the remaining step.
    (geo_filler / "epochs/1001/geometry.shapes.bin").unlink()
    assert (geo_drc / "epochs/1002/geometry.shapes.bin").read_bytes() == shared_shapes


def test_deduplicates_all_v2_instancing_files(tmp_path):
    blobs = {name: key.encode() * 1024 for key, name in V2_FILES.items()}
    routing, filler = (
        _write_step_geometry(tmp_path, step, "1", blobs=blobs, manifest="schema_version=2\n")
        for step in ("routing_ecc", "filler_ecc")
    )
    assert deduplicate_step_geometry(filler, tmp_path) == sum(map(len, blobs.values()))
    for name in blobs:
        assert (filler / "epochs/1" / name).samefile(routing / "epochs/1" / name)


def test_dedup_handles_missing_directories_and_rerun_is_idempotent(tmp_path):
    assert deduplicate_step_geometry(tmp_path / "missing" / "output" / "geometry", tmp_path) == 0

    shared = b"DATA" * 2048
    geo_a = _write_step_geometry(
        tmp_path, "12_filler_ecc", "10", blobs={"geometry.shapes.bin": shared}
    )
    geo_b = _write_step_geometry(
        tmp_path, "14_drc_ecc", "20", blobs={"geometry.shapes.bin": shared}
    )

    assert deduplicate_step_geometry(geo_b) == len(shared)
    assert deduplicate_step_geometry(geo_b) == 0
    assert (geo_a / "epochs/10/geometry.shapes.bin").stat().st_ino == (
        geo_b / "epochs/20/geometry.shapes.bin"
    ).stat().st_ino
