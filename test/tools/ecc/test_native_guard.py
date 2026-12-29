import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.engine.db import EngineDB
from chipcompiler.runtime.protocol.termination import in_step_worker
from chipcompiler.tools import ecc, eda
from chipcompiler.tools.ecc import corner_runner, native_guard
from chipcompiler.tools.ecc.design_input import DesignInputSpec
from chipcompiler.tools.ecc.native_guard import install_native_crash_guard


@pytest.fixture(autouse=True)
def _no_pipe(monkeypatch):
    monkeypatch.delenv("ECOS_CRASH_PIPE_FD", raising=False)


def test_guard_resolves_wrapper_and_raw_per_process(monkeypatch):
    install = Mock(return_value=True)
    binding = SimpleNamespace(install_crash_handler=install)
    install_native_crash_guard(SimpleNamespace(get_ecc=lambda: binding))
    install_native_crash_guard(SimpleNamespace(ecc=binding))
    eda._install_native_crash_guard(binding, tool_id="ecc")
    assert install.call_count == 1 and install.call_args.args == ("", True)
    monkeypatch.setattr(native_guard.os, "getpid", lambda: 123456789)
    install_native_crash_guard(binding)
    assert install.call_count == 2
    install_native_crash_guard(SimpleNamespace(install_crash_handler=install))
    assert install.call_count == 3


def test_guard_requires_real_pipe_installer_and_retries_failure(monkeypatch):
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        monkeypatch.setenv("ECOS_CRASH_PIPE_FD", str(writer))
        with pytest.raises(RuntimeError, match="install_crash_handler_fd"):
            install_native_crash_guard(SimpleNamespace(install_crash_handler=lambda *_: True))
        with pytest.raises(RuntimeError, match="None"):
            install_native_crash_guard(None, tool_id="ecc")
        install_native_crash_guard(None, tool_id="klayout")
        install = Mock(side_effect=[False, True])
        binding = SimpleNamespace(install_crash_handler_fd=install)
        with pytest.raises(RuntimeError, match="returned False"):
            install_native_crash_guard(binding)
        install_native_crash_guard(binding)
        install_native_crash_guard(binding)
        assert install.call_args.args == (writer, True)
        assert install.call_count == 2
    finally:
        os.close(writer)
        os.close(reader)
    with pytest.raises(RuntimeError, match="Invalid ECOS_CRASH_PIPE_FD"):
        install_native_crash_guard(binding)


def test_guard_rejects_read_end_and_regular_file(tmp_path, monkeypatch):
    install = Mock(return_value=True)
    with (tmp_path / "file").open("wb") as file:
        reader, writer = os.pipe()
        try:
            for fd in (reader, file.fileno()):
                monkeypatch.setenv("ECOS_CRASH_PIPE_FD", str(fd))
                with pytest.raises(RuntimeError, match="Invalid ECOS_CRASH_PIPE_FD"):
                    install_native_crash_guard(SimpleNamespace(install_crash_handler_fd=install))
        finally:
            os.close(reader)
            os.close(writer)
    install.assert_not_called()


@pytest.mark.parametrize("fd", ["", "xyz", "-1", "999999999999999999999"])
def test_reject_invalid_pipe_descriptor(monkeypatch, fd):
    monkeypatch.setenv("ECOS_CRASH_PIPE_FD", fd)
    install = Mock(return_value=True)
    with pytest.raises(RuntimeError, match="Invalid ECOS_CRASH_PIPE_FD"):
        install_native_crash_guard(SimpleNamespace(install_crash_handler_fd=install))
    install.assert_not_called()


def test_guard_failure_prevents_database_initialization(tmp_path, monkeypatch):
    binding = SimpleNamespace(install_crash_handler=Mock(return_value=False))
    monkeypatch.setitem(sys.modules, "ecc_tools_bin.ecc_py", binding)
    initialize = Mock()
    monkeypatch.setattr(ecc, "create_db_engine", initialize)
    with in_step_worker(), pytest.raises(RuntimeError, match="returned False"):
        EngineDB(Workspace(directory=tmp_path)).create_db_engine(EccStep(name="placement"))
    initialize.assert_not_called()


def test_installation_precedes_worker_and_corner_db_initialization(tmp_path, monkeypatch):
    events = []
    binding = SimpleNamespace(install_crash_handler=lambda *_: events.append("guard") or True)
    monkeypatch.setitem(sys.modules, "ecc_tools_bin.ecc_py", binding)
    monkeypatch.setattr(ecc, "create_db_engine", lambda *_: events.append("db_init"))
    with in_step_worker():
        EngineDB(Workspace(directory=tmp_path)).create_db_engine(EccStep(name="placement"))
    assert events == ["guard", "db_init"]

    module = SimpleNamespace(
        ecc=SimpleNamespace(install_crash_handler=lambda *_: events.append("guard") or True),
        init_config=lambda **_: events.append("config"),
        init_techlef=lambda *_: events.append("techlef"),
        init_lefs=lambda *_: events.append("lefs"),
        read_def=lambda *_: events.append("def") or True,
        close=lambda: events.append("close"),
    )
    monkeypatch.setattr(corner_runner, "ECCToolsModule", lambda: module)
    design = DesignInputSpec("db", "tech", ("lef",), "chip.def.gz", None, "chip")
    with corner_runner.isolated_corner_module(design, tmp_path, tmp_path):
        events.append("run")
    assert events[2:] == ["guard", "config", "techlef", "lefs", "def", "run", "close"]
