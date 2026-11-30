import gzip
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc.eccdb_module import EccDbModule


def test_gds_save_requires_layer_map(tmp_path):
    native = Mock()
    module = EccDbModule(native)

    with pytest.raises(ValueError, match="set pdk.mapping_file"):
        module.gds_save(tmp_path / "design.gds.gz", "")

    native.write_gds.assert_not_called()


def test_def_save_creates_parent_for_gzip_output(tmp_path):
    native = Mock()
    native.write_def.side_effect = lambda path: Path(path).write_bytes(b"DESIGN top ;")
    output = tmp_path / "new" / "design.def.gz"

    assert EccDbModule(native).def_save(output)
    assert gzip.decompress(output.read_bytes()) == b"DESIGN top ;"
