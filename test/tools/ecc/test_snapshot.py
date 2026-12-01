from types import SimpleNamespace

from chipcompiler.data import Workspace
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot


def test_thumbnail_is_staged_in_its_new_destination_parent(tmp_path):
    output = SimpleNamespace(
        db=tmp_path / "output" / "design.edb",
        image=tmp_path / "other" / "nested" / "thumbnail.png",
    )
    step = SimpleNamespace(name="routing", output=output)

    def save_data(path, *, codec):
        path.write_bytes(b"bundle")

    def render_thumbnail(path):
        assert path.parent.parent == output.image.parent
        path.write_bytes(b"thumbnail")

    module = SimpleNamespace(save_data=save_data, render_thumbnail_png=render_thumbnail)

    assert save_eccdb_snapshot(Workspace(directory=tmp_path), step, module)
    assert output.db.read_bytes() == b"bundle"
    assert output.image.read_bytes() == b"thumbnail"


def test_numbered_filler_without_geometry_removes_stale_thumbnail(tmp_path):
    output_dir = tmp_path / "13_filler_ecc" / "output"
    output_dir.mkdir(parents=True)
    old_image = output_dir / "thumbnail.png"
    old_image.touch()
    step = SimpleNamespace(
        name="filler",
        tool="ecc",
        output=SimpleNamespace(db=output_dir / "design.edb", image=None),
    )

    def save_data(path, *, codec):
        path.write_bytes(b"bundle")
        return True

    module = SimpleNamespace(save_data=save_data)
    assert save_eccdb_snapshot(Workspace(directory=tmp_path), step, module)
    assert step.output.db.read_bytes() == b"bundle"
    assert not old_image.exists()
    assert not (tmp_path / "filler_ecc").exists()
