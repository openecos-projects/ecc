import gzip
import os
import shutil
from dataclasses import replace
from unittest.mock import Mock

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.handshake import (
    DesignFiles,
    load_response,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.files import REQ_FILE, RSP_FILE
from chipcompiler.tools.ecc.artifact_reuse import reusable_design_exports, save_design_files
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, database_type
from chipcompiler.utility.path import require_path
from test.flow_fixture import bind_design_producer


@pytest.mark.parametrize(
    ("compressed", "suffix", "reusable"),
    [
        (False, ".def", True),
        (False, ".def.gz", False),
        (True, ".def", False),
        (True, ".def.gz", True),
    ],
)
def test_reuse_uppercase_gzip_suffixes(tmp_path, compressed, suffix, reusable):
    output = tmp_path / "routing_ecc" / "output"
    output.mkdir(parents=True)
    bundle, definition, verilog = (output / name for name in ("design.edb", "in.def.GZ", "in.v.GZ"))
    bundle.touch()
    contents = b"DESIGN top ;"
    definition.write_bytes(gzip.compress(contents) if compressed else contents)
    verilog.write_text("module top; endmodule")
    (output.parent / "subflow.json").touch()
    step = build_step(
        Workspace(directory=tmp_path),
        "sta",
        definition,
        verilog,
        bundle,
        output_def=tmp_path / f"out{suffix}",
        output_verilog=tmp_path / "out.v.gz",
    )
    bind_design_producer(step, DesignFiles(db=bundle, def_=definition, verilog=verilog))

    assert reusable_design_exports(step) == DesignFiles(def_=definition if reusable else None)


@pytest.mark.parametrize(
    ("step_name", "same_directory", "has_database", "has_request", "copy_def", "copy_verilog"),
    [
        ("lvs", False, True, True, False, False),
        ("lvs", True, True, True, True, False),
        ("sta", False, True, True, False, False),
        ("sta", True, False, True, False, False),
        ("sta", True, True, True, True, True),
        ("sta", True, True, False, False, False),
    ],
)
def test_reuse_only_exports_of_loaded_database(
    tmp_path, step_name, same_directory, has_database, has_request, copy_def, copy_verilog
):
    source = tmp_path / "routing_ecc" / "output"
    source.mkdir(parents=True)
    views = source if same_directory else tmp_path / "other"
    views.mkdir(exist_ok=True)
    database, definition, verilog = source / "design.edb", views / "in.def.gz", views / "in.v.gz"
    database.touch()
    definition.write_bytes(b"DEF")
    verilog.write_bytes(b"input netlist")
    (source.parent / "subflow.json").touch()
    step = build_step(
        Workspace(directory=tmp_path),
        step_name,
        definition,
        verilog,
        database if has_database else None,
    )
    request = bind_design_producer(step, DesignFiles(db=database, def_=definition, verilog=verilog))
    if not has_request:
        (request.directory / "req.json").unlink()
    module = Mock()
    module.loaded_from_bundle.return_value = True

    save_design_files(step, module, reuse_inputs=True)

    output_def = require_path(step.output.def_, "output DEF")
    output_verilog = require_path(step.output.verilog, "output Verilog")
    if copy_def:
        assert output_def.read_bytes() == definition.read_bytes()
        module.def_save.assert_not_called()
    else:
        module.def_save.assert_called_once_with(def_path=output_def)
    if copy_verilog:
        assert output_verilog.read_bytes() == verilog.read_bytes()
        module.verilog_save.assert_not_called()
    else:
        assert not output_verilog.exists()
        module.verilog_save.assert_called_once_with(output_verilog=output_verilog)


@pytest.mark.parametrize(
    "case",
    [
        "current",
        "stale_bundle",
        "stale_exports",
        "missing_marker",
        "missing_response",
        "other_attempt",
        "other_request_def",
        "other_response_def",
    ],
)
def test_exports_require_producer_attempt_and_fresh_bundle(tmp_path, case):
    producer = tmp_path / "routing_ecc"
    output = producer / "output"
    output.mkdir(parents=True)
    bundle, definition, verilog = (
        output / name for name in ("design.edb", "gcd.def.gz", "gcd.v.gz")
    )
    for artifact in (bundle, definition, verilog):
        artifact.write_bytes(artifact.name.encode())
        os.utime(artifact, ns=(10, 10))
    marker = producer / "subflow.json"
    if case != "missing_marker":
        marker.touch()
        os.utime(marker, ns=(20, 20))
    design = DesignFiles(db=bundle, def_=definition, verilog=verilog)
    step = build_step(Workspace(directory=tmp_path), "sta", definition, verilog, bundle)
    request = bind_design_producer(step, design)
    if case == "other_attempt":
        assert request.design_source is not None
        write_request(
            replace(request, design_source=replace(request.design_source, attempt_id="old"))
        )
    elif case == "other_request_def":
        inputs = replace(request.inputs, design=replace(design, def_=output / "other.def.gz"))
        write_request(replace(request, inputs=inputs))
    elif case == "other_response_def":
        response = load_response(producer)
        assert response is not None
        write_response(producer, replace(response, design=replace(design, def_=None)))
    elif case == "missing_response":
        (producer / "rsp.json").unlink()
    elif case == "stale_bundle":
        bundle.write_bytes(b"replacement database")
        os.utime(bundle, ns=(30, 30))
    elif case == "stale_exports":
        producer_request = producer / REQ_FILE
        producer_request.touch()
        os.utime(producer_request, ns=(11, 11))
    module = Mock()
    module.loaded_from_bundle.return_value = True

    save_design_files(step, module, reuse_inputs=True)

    output_def = require_path(step.output.def_, "output DEF")
    output_verilog = require_path(step.output.verilog, "output Verilog")
    if case == "current":
        assert output_def.read_bytes() == definition.read_bytes()
        module.def_save.assert_not_called()
    else:
        module.def_save.assert_called_once_with(def_path=output_def)
    if case in {"current", "other_request_def", "other_response_def"}:
        assert output_verilog.read_bytes() == verilog.read_bytes()
        module.verilog_save.assert_not_called()
    else:
        module.verilog_save.assert_called_once_with(output_verilog=output_verilog)


@pytest.mark.parametrize(
    ("changed_file", "before_copy"),
    [("bundle", True), ("bundle", False), ("def", False), ("verilog", False)],
)
def test_save_design_files_revalidates_staged_exports(
    tmp_path, monkeypatch, changed_file, before_copy
):
    upstream = tmp_path / "routing_ecc" / "output"
    upstream.mkdir(parents=True)
    bundle, definition, verilog = (upstream / name for name in ("design.edb", "in.def", "in.v"))
    lef = tmp_path / "tech.lef"
    lef.write_text("VERSION 5.8 ;\nUNITS\n DATABASE MICRONS 1000 ;\nEND UNITS\nEND LIBRARY\n")
    definition.write_text(
        "VERSION 5.8 ;\nDESIGN loaded ;\nUNITS DISTANCE MICRONS 1000 ;\n"
        "DIEAREA ( 0 0 ) ( 1000 1000 ) ;\nEND DESIGN\n"
    )
    verilog.write_text("module loaded; endmodule\n")
    database_type().open_lef_def([lef], definition).write_binary(bundle, codec="none")
    (upstream.parent / "subflow.json").touch()
    output_def, output_verilog = tmp_path / "out.def", tmp_path / "out.v"
    step = build_step(
        Workspace(directory=tmp_path),
        "sta",
        definition,
        verilog,
        bundle,
        output_def,
        output_verilog,
    )
    design = DesignFiles(db=bundle, def_=definition, verilog=verilog)
    bind_design_producer(step, design)
    module = EccDbModule()
    assert module.load_data(bundle)
    save_def = Mock(wraps=module.def_save)
    save_verilog = Mock(wraps=module.verilog_save)
    monkeypatch.setattr(module, "def_save", save_def)
    monkeypatch.setattr(module, "verilog_save", save_verilog)

    changed = {"bundle": bundle, "def": definition, "verilog": verilog}[changed_file]
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"replacement design")
    shutil.copystat(changed, replacement)
    if changed == verilog:
        replacement_ns = (upstream.parent / RSP_FILE).stat().st_mtime_ns + 1_000_000_000
        os.utime(replacement, ns=(replacement_ns, replacement_ns))
    copyfile = shutil.copyfile

    def copy_with_replacement(source, destination):
        copied = copyfile(source, destination)
        if source == definition:
            replacement.replace(changed)
        return copied

    if before_copy:
        replacement.replace(changed)
    else:
        monkeypatch.setattr(shutil, "copyfile", copy_with_replacement)
    assert reusable_design_exports(step) == DesignFiles(def_=definition, verilog=verilog)

    save_design_files(step, module, reuse_inputs=True)

    assert not replacement.exists()
    if changed == verilog:
        save_def.assert_not_called()
        assert output_def.read_bytes() == definition.read_bytes()
    else:
        save_def.assert_called_once_with(def_path=output_def)
        assert "DESIGN loaded ;" in output_def.read_text()
    if changed != definition:
        save_verilog.assert_called_once_with(output_verilog=output_verilog)
        assert "module loaded(" in output_verilog.read_text()
    else:
        save_verilog.assert_not_called()
        assert output_verilog.read_bytes() == verilog.read_bytes()
