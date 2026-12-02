import gzip
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type


@pytest.mark.parametrize("change", ["revision", "replacement", "mtime"])
def test_loaded_bundle_is_reusable_until_source_or_revision_changes(tmp_path, change):
    bundle = tmp_path / "design.edb"
    database_type().create_empty().write_binary(bundle, codec="none")
    module = EccDbModule()
    assert module.load_data(bundle)

    assert module.loaded_from_bundle(bundle)
    if change == "revision":
        module.eccdb_database.netlist.create_net("new_net")
    else:
        mtime = bundle.stat().st_mtime_ns
        if change == "replacement":
            replacement = tmp_path / "replacement.edb"
            replacement.write_bytes(bundle.read_bytes())
            os.utime(replacement, ns=(mtime, mtime))
            replacement.replace(bundle)
        else:
            os.utime(bundle, ns=(mtime, mtime + 1))
    assert not module.loaded_from_bundle(bundle)


def test_gds_save_requires_layer_map(tmp_path):
    native = Mock()
    module = EccDbModule(native)

    with pytest.raises(ValueError, match="set pdk.mapping_file"):
        module.gds_save(tmp_path / "design.gds.gz", "")

    native.write_gds.assert_not_called()


def test_gds_save_passes_libraries_to_native_writer(tmp_path: Path) -> None:
    native = Mock()
    module = EccDbModule(native)
    output = tmp_path / "design.gds"
    mapping = tmp_path / "layers.map"
    libraries = [tmp_path / "library.gds"]

    assert module.gds_save(output, mapping, lib_gds_paths=libraries) is True
    native.write_gds.assert_called_once_with(output, mapping, libraries)


def test_def_save_creates_parent_for_gzip_output(tmp_path):
    native = Mock()
    native.write_def.side_effect = lambda path: Path(path).write_bytes(b"DESIGN top ;")
    output = tmp_path / "new" / "design.def.gz"

    assert EccDbModule(native).def_save(output)
    assert gzip.decompress(output.read_bytes()) == b"DESIGN top ;"


def test_drc_and_lvs_honor_thread_budget_and_explicit_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("ECC_THREADS", "6")
    native = Mock()
    module = EccDbModule(native)
    module.read_lvs_verilog(tmp_path / "source.v", "top")
    module.init_drc(tmp_path)
    module.run_drc()
    module.init_lvs(tmp_path, thread_number=3)
    module.run_lvs()
    native.run_drc.assert_called_once_with(
        options={"thread_number": 6, "temp_directory_path": str(tmp_path)}
    )
    native.run_lvs.assert_called_once_with(
        options={
            "thread_number": 3,
            "temp_directory_path": str(tmp_path),
            "reference_verilog": str(tmp_path / "source.v"),
            "top_module": "top",
        }
    )
