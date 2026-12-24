"""The geometry snapshot still includes PDN and routing after thumbnail export."""

import struct
from unittest.mock import Mock

from PIL import Image

from chipcompiler.tools.ecc.module import ECCToolsModule
from test.tools.ecc.test_geometry_reuse import _geometry


def test_native_thumbnail_shows_placement_without_metal(tmp_path):
    geometry = tmp_path / "geometry"
    fields = _geometry(geometry)
    png = tmp_path / "chip_filler.png"

    def table(kind, size, rows):
        return struct.pack(
            "<QIIHHIQQQQ",
            0x454347454F4D3031,
            1,
            56,
            kind,
            0,
            size,
            len(rows),
            size * len(rows),
            0,
            0,
        ) + b"".join(rows)

    cells = [(100, 200, 400, 700), (450, 500, 455, 502), (0, 400, 60, 600)]
    shapes = geometry / fields["shapes"]
    owners = geometry / fields["owners"]
    manifest = geometry / "geometry.manifest"
    original = manifest.read_bytes()
    module = object.__new__(ECCToolsModule)
    module.ecc = Mock()
    baseline = b""
    for extra in ([], [7, 6, 11]):
        kinds = [1, 4, 4, 4, *extra]
        boxes = [(0, 0, 1000, 1000), *cells, *[(0, 0, 1000, 1000) for _ in extra]]
        owners.write_bytes(table(4, 40, [struct.pack("<B39x", k) for k in kinds]))
        binary = table(
            2,
            56,
            [struct.pack("<Q6xBB4xI16x4i", i + 1, 3, 1, i, *box) for i, box in enumerate(boxes)],
        )
        shapes.write_bytes(binary)
        module.geometry_snapshot_save(geometry, thumbnail_path=png)
        assert manifest.read_bytes() == original and shapes.read_bytes() == binary
        with Image.open(png) as image:
            background = image.getpixel((700, 500))
            assert all(
                image.getpixel(pt) != background for pt in [(200, 500), (464, 511), (30, 500)]
            )
        if not extra:
            baseline = png.read_bytes()
        else:
            assert png.read_bytes() == baseline
