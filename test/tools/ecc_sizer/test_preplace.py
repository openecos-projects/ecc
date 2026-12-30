import gzip
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import SkippableStepEnum, StepEnum
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools.ecc_sizer import builder, runner
from chipcompiler.tools.ecc_sizer.net_order import order_sizer_nets
from test.tools.managed import completed

from ._sizer_helpers import _sizer_runtime, _subflow_states, _workspace, _write_staging

_HEADER = b'VERSION 5.8 ;\nBUSBITCHARS "[]" ;\nDESIGN demo ;\nNETS 3 ;\n'
_BIT = b"    - valid[0] ( PIN valid[0] ) ;\n"
_DERIVED = b"    - valid[0]_buf ( u Y )\n      ( v A ) + USE SIGNAL ;\n"
_NEXT = b"    - valid[1] ( PIN valid[1] ) ;\n"
_END = b"END NETS\nEND DESIGN\n"
_STAGED = _HEADER + _BIT + _DERIVED + _NEXT + _END
_ORDERED = _HEADER + _BIT + _NEXT + _DERIVED + _END


@pytest.mark.parametrize("publish_failure,snapshot", [(False, True), (True, True), (False, False)])
def test_preplace_publishes_native_pair_without_legalization(
    tmp_path, monkeypatch, publish_failure, snapshot
):
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    workspace = _workspace(tmp_path)
    (workspace.directory / "home").mkdir(parents=True, exist_ok=True)
    step: Any = builder.build_step(
        workspace, StepEnum.PREPLACE.value, Path("input.def"), Path("input.v")
    )
    if not snapshot:
        step.output.db = None
    builder.build_step_space(step)
    builder.build_step_config(workspace, step)
    command = step.script.sizer_cmd.read_text()
    assert "-preplace\n" in command
    assert "-use_gr_rc 0\n" in command
    assert "-spef" not in command
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(runner, "is_sizer_runtime_exist", lambda: True)
    monkeypatch.setattr(runner, "is_dreamplace_exist", lambda: False)

    def open_result(_workspace, result_step):
        assert gzip.decompress(result_step.input.def_.read_bytes()) == _ORDERED
        return SimpleNamespace(
            save_data=lambda path, **_: path.write_bytes(b"EDB"),
            close=lambda: None,
        )

    monkeypatch.setattr(
        runner.ecc_runner,
        "create_db_engine",
        open_result,
    )

    monkeypatch.setattr(runner, "prepare_timing_context", lambda *_: None)
    native_calls = []
    monkeypatch.setattr(runner, "min_corner_libs", lambda _: ["fixture_ff.lib"])

    def native_run(self, spec):
        native_calls.append(spec)
        _write_staging(step)
        builder.sizer_staging_def(step).write_bytes(gzip.compress(_STAGED))
        return completed(spec)

    def render_thumbnail(_bundle, target):
        target.write_bytes(b"thumbnail")
        return True

    monkeypatch.setattr("chipcompiler.tools.ecc.snapshot.render_thumbnail", render_thumbnail)

    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", native_run)
    if publish_failure:
        move = runner.move_file_atomic

        def fail_verilog(source, destination):
            if destination == step.output.verilog:
                raise OSError("write failed")
            return move(source, destination)

        monkeypatch.setattr(runner, "move_file_atomic", fail_verilog)
    state = runner.run_step(workspace, step)
    assert state is (not publish_failure)
    assert len(native_calls) == 1
    assert _subflow_states(step) == {
        "run preplace": "Success",
        "save data": "Incomplete" if publish_failure else "Success",
    }
    if publish_failure:
        assert not step.output.def_.exists() and not step.output.verilog.exists()
    else:
        assert (
            gzip.decompress(step.output.def_.read_bytes()),
            step.output.verilog.read_text(),
        ) == (
            _ORDERED if snapshot else _STAGED,
            "module gcd; endmodule\n",
        )


@pytest.mark.parametrize(
    "source",
    [
        _ORDERED,
        _HEADER.replace(b"NETS 3", b"NETS 0") + _END,
        _STAGED.replace(b'"[]"', b'"<>"'),
        _STAGED.replace(b"NETS 3", b"NETS 4"),
        _STAGED.replace(b"valid[0]_buf", rb"valid\[0\]_buf"),
        _STAGED.replace(b" + USE SIGNAL", b' + PROPERTY expr "a;b"'),
        _STAGED.replace(b"NETS 3", b"SPECIALNETS 3"),
        _STAGED.replace(_DERIVED, b""),
        _STAGED.replace(_NEXT, _BIT),
        _STAGED.replace(b"valid[0]_buf", b"valid[0]a").replace(b"valid[1]", b"z"),
    ],
)
def test_sizer_preserves_unaffected_or_noncanonical_def(tmp_path, source):
    path = tmp_path / "sizer.def.gz"
    original = gzip.compress(source, mtime=123)
    path.write_bytes(original)
    order_sizer_nets(path)
    assert path.read_bytes() == original


def test_sizer_preserves_negative_bit_and_reorders_literal_inner_index(tmp_path):
    path = tmp_path / "sizer.def.gz"
    bit = b"    - data[-1] ( PIN data[-1] ) ;\n"
    scalar = b"    - data[-1][0] ( u Y ) ;\n"
    sibling = b"    - data[0] ( PIN data[0] ) ;\n"
    path.write_bytes(gzip.compress(_HEADER + bit + scalar + sibling + _END))
    order_sizer_nets(path)
    assert gzip.decompress(path.read_bytes()) == _HEADER + bit + sibling + scalar + _END


@pytest.mark.parametrize("snapshot", [True, False])
@pytest.mark.parametrize("label", ["Sizer", "Sizer FF hold repair", "Sizer post-DP DRV repair"])
def test_timing_pass_orders_only_fresh_snapshot_inputs(tmp_path, monkeypatch, label, snapshot):
    step = builder.build_step(
        _workspace(tmp_path), SkippableStepEnum.TIMING_OPT.value, Path("in.def"), Path("in.v")
    )
    if not snapshot:
        step.output.db = None
    staged = builder.sizer_staging_def(step)

    def run(self, spec):
        _write_staging(step)
        staged.write_bytes(gzip.compress(_STAGED))
        return completed(spec)

    monkeypatch.setattr(runner, "get_sizer_command", lambda: ["sizer"])
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", run)
    assert runner._run_sizer_pass(
        "env",
        "cmd",
        step=step,
        pass_id="setup",
        invocation_id="setup",
        output_dir=tmp_path,
        log_path=tmp_path / "log",
        label=label,
    )
    assert gzip.decompress(staged.read_bytes()) == (_ORDERED if snapshot else _STAGED)


def test_corrupt_timing_pass_cannot_publish_a_partial_pair(tmp_path, monkeypatch):
    step = builder.build_step(
        _workspace(tmp_path), SkippableStepEnum.TIMING_OPT.value, Path("in.def"), Path("in.v")
    )
    staged = builder.sizer_staging_def(step)

    def run(self, spec):
        _write_staging(step)
        staged.write_bytes(gzip.compress(_STAGED)[:-5])
        return completed(spec)

    monkeypatch.setattr(runner, "get_sizer_command", lambda: ["sizer"])
    monkeypatch.setattr(ProcessManagedToolRunner, "invoke", run)
    assert not runner._run_sizer_pass(
        "env",
        "cmd",
        step=step,
        pass_id="setup",
        invocation_id="setup",
        output_dir=tmp_path,
        log_path=tmp_path / "log",
        label="Sizer",
    )
    assert not staged.exists()
    assert not builder.sizer_staging_verilog(step).exists()
