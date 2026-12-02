import os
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
from chipcompiler.data.handshake.files import REQ_FILE
from chipcompiler.tools.ecc.artifact_reuse import save_design_files
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.utility.path import require_path
from test.flow_fixture import bind_design_producer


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
