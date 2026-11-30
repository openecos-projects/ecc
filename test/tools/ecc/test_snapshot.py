from types import SimpleNamespace

from chipcompiler.data import Workspace
from chipcompiler.tools.ecc.snapshot import publish_snapshot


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

    assert publish_snapshot(Workspace(directory=tmp_path), step, module)
    assert output.db.read_bytes() == b"bundle"
    assert output.image.read_bytes() == b"thumbnail"
