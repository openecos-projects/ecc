import gzip
import json
import os
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.tools.ecc import eccdb_module
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.utility import threads

eccdb = import_module("ecc_tools_bin.ecc_py").eccdb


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


def test_replay_reads_geometry_from_the_loaded_session(tmp_path, monkeypatch):
    from chipcompiler.replay.capture import capture_native

    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    native = Mock()
    native.replay_geometry.return_value = '{"instances": ["u1"]}'
    capture_native(EccDbModule(native), force_full=True)
    assert json.loads((tmp_path / "native-input.json").read_text())["objects"] == {
        "instances": ["u1"]
    }


def test_gds_save_requires_layer_map(tmp_path):
    native = Mock()
    module = EccDbModule(native)

    with pytest.raises(ValueError, match="set pdk.mapping_file"):
        module.gds_save(tmp_path / "design.gds.gz", "")

    native.write_gds.assert_not_called()


@pytest.mark.parametrize(
    ("has_libraries", "transitive_merge", "export_report", "reports_masters"),
    [
        (True, True, True, True),
        (True, True, False, False),
        (True, False, True, False),
        (False, True, True, True),
    ],
)
def test_gds_save_collects_supported_native_reports(
    tmp_path, monkeypatch, has_libraries, transitive_merge, export_report, reports_masters
):
    monkeypatch.setattr(eccdb, "GDS_TRANSITIVE_LIBRARY_MERGE", transitive_merge, raising=False)
    monkeypatch.setattr(eccdb, "GDS_EXPORT_REPORT", export_report, raising=False)
    native = Mock()
    native.write_gds.return_value = {"abstract_masters": ("MACRO",)}
    module = EccDbModule(native)
    output = tmp_path / "design.gds"
    mapping = tmp_path / "layers.map"
    libraries = [tmp_path / "library.gds"] if has_libraries else []

    assert module.gds_save(output, mapping, lib_gds_paths=libraries) == (
        ["MACRO"] if reports_masters else []
    )
    options = {"return_report": True} if reports_masters else {}
    native.write_gds.assert_called_once_with(output, mapping, libraries, **options)


@pytest.mark.parametrize(
    ("native_threads", "budget", "available_cpus", "compression_threads"),
    [(True, "1", 16, 1), (True, None, 16, 8), (True, None, 4, 4), (False, "1", 16, None)],
)
def test_save_data_passes_compression_threads_to_supported_writer(
    tmp_path, monkeypatch, native_threads, budget, available_cpus, compression_threads
):
    monkeypatch.setattr(eccdb, "NATIVE_THREAD_OVERRIDES", native_threads, raising=False)
    monkeypatch.setattr(threads, "_available_cpus", lambda: available_cpus)
    if budget is None:
        monkeypatch.delenv("ECC_THREADS", raising=False)
    else:
        monkeypatch.setenv("ECC_THREADS", budget)
    native = Mock()
    output = tmp_path / "design.edb"

    assert EccDbModule(native).save_data(output, codec="zstd")

    options = {} if compression_threads is None else {"compression_threads": compression_threads}
    native.write_binary.assert_called_once_with(output, codec="zstd", **options)


def test_def_save_delegates_gzip_to_native_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(eccdb, "NATIVE_DEF_GZIP", True, raising=False)
    gzip_open = Mock()
    monkeypatch.setattr(gzip, "open", gzip_open)
    output = tmp_path / "design.def.gz"
    output.write_bytes(gzip.compress(b"DESIGN original ;"))
    output.chmod(0o444)
    original_inode = output.stat().st_ino
    native = Mock()

    def write_def(staged):
        assert staged.name == output.name
        assert staged.parent.parent == output.parent
        staged.write_bytes(gzip.compress(b"DESIGN top ;"))

    native.write_def.side_effect = write_def

    assert EccDbModule(native).def_save(output)
    native.write_def.assert_called_once()
    gzip_open.assert_not_called()
    assert output.stat().st_ino != original_inode
    assert gzip.decompress(output.read_bytes()) == b"DESIGN top ;"
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize("write_fails", [False, True])
def test_def_save_native_gzip_stages_symlink_replacement(tmp_path, monkeypatch, write_fails):
    monkeypatch.setattr(eccdb, "NATIVE_DEF_GZIP", True, raising=False)
    target = tmp_path / "original.def.gz"
    target.write_bytes(b"original")
    output = tmp_path / "design.def.GZ"
    output.symlink_to(target)
    native = Mock()

    def write_def(staged):
        assert staged.name == output.name
        assert staged.parent.parent == output.parent
        staged.write_bytes(gzip.compress(b"DESIGN top ;"))
        if write_fails:
            raise OSError("DEF write failed")

    native.write_def.side_effect = write_def
    module = EccDbModule(native)

    if write_fails:
        with pytest.raises(OSError, match="DEF write failed"):
            module.def_save(output)
        assert output.readlink() == target
    else:
        assert module.def_save(output)
        assert not output.is_symlink()
        assert gzip.decompress(output.read_bytes()) == b"DESIGN top ;"
    assert target.read_bytes() == b"original"
    assert set(tmp_path.iterdir()) == {target, output}


def test_uppercase_gzip_def_round_trips_on_legacy_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(eccdb, "NATIVE_DEF_GZIP", False, raising=False)
    native = Mock()
    native.write_def.side_effect = lambda path: Path(path).write_bytes(b"DESIGN top ;")
    output = tmp_path / "new" / "design.def.GZ"
    module = EccDbModule(native)

    assert module.def_save(output)
    assert gzip.decompress(output.read_bytes()) == b"DESIGN top ;"
    (plain,) = native.write_def.call_args.args
    assert plain.name == "design.def"
    assert list(output.parent.iterdir()) == [output]

    lef = tmp_path / "tech.lef"
    module.init_techlef(lef)
    legacy = Mock()

    def open_lef_def(lefs, path):
        assert lefs == [lef]
        assert path.name == "design.def"
        assert path.read_bytes() == b"DESIGN top ;"
        return legacy

    legacy.open_lef_def.side_effect = open_lef_def
    monkeypatch.setattr(eccdb_module, "database_type", lambda: legacy)

    assert module.read_def(output)
    legacy.open_lef_def.assert_called_once()
    assert not legacy.open_lef_def.call_args.args[1].exists()
    assert module.eccdb_database is legacy


def test_legacy_read_def_opens_plain_text_with_uppercase_gzip_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr(eccdb, "NATIVE_DEF_GZIP", False, raising=False)
    definition = tmp_path / "design.def.GZ"
    definition.write_bytes(b"DESIGN top ;")
    legacy = Mock()
    monkeypatch.setattr(eccdb_module, "database_type", lambda: legacy)
    gzip_open = Mock(wraps=gzip.open)
    monkeypatch.setattr(gzip, "open", gzip_open)

    assert EccDbModule().read_def(definition)

    gzip_open.assert_not_called()
    legacy.open_lef_def.assert_called_once_with([], definition)


@pytest.mark.parametrize("thread_mode", ["native", "legacy", "unset"])
@pytest.mark.parametrize("tool", ["fp", "simple_fp", "rcx"])
def test_thread_budget_for_fp_and_rcx(tmp_path, monkeypatch, thread_mode, tool):
    monkeypatch.setattr(eccdb, "NATIVE_THREAD_OVERRIDES", thread_mode == "native", raising=False)
    if thread_mode == "unset":
        monkeypatch.delenv("ECC_THREADS", raising=False)
    else:
        monkeypatch.setenv("ECC_THREADS", "6")

    source = tmp_path / "config.json"
    floorplan = tool != "rcx"
    key = "thread_number" if floorplan else "thread_num"
    payload = {"ifp": {key: 3}} if floorplan else {key: 3}
    source.write_text(json.dumps(payload))
    native = Mock()
    module = EccDbModule(native)
    run = native.run_fp if floorplan else native.run_rcx
    observed_configs = []
    run.side_effect = lambda path, *_: observed_configs.append(json.loads(Path(path).read_text()))
    if floorplan:
        module.init_fp(source)
    else:
        module.init_rcx(source)

    assert getattr(module, f"run_{tool}")()

    options: dict[str, bool | int] = {"simple": True} if tool == "simple_fp" else {}
    config = source
    observed = payload
    if thread_mode == "native":
        options["thread_number"] = 6
    elif thread_mode == "legacy":
        config = Path(run.call_args.args[0])
        assert config != source and config.parent == source.parent
        config = str(config)
        observed = {"ifp": {key: 6}} if floorplan else {key: 6}
    expected_args = (config, options) if options else (config,)
    run.assert_called_once_with(*expected_args)
    assert observed_configs == [observed]
    assert json.loads(source.read_text()) == payload
    assert list(tmp_path.iterdir()) == [source]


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
