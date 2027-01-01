"""Native build identity includes runtime content even when versions stay constant."""

import os
import re
import shutil
import subprocess
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.engine.identity import tools as tool_identity

_TOOLS = {tool.value for tool in ToolName}
_ELF = b"\x7fELF" + bytes(80)


def _write(path: Path, raw: bytes = _ELF) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(0o755)


def _wrapped(root: Path, program: str) -> None:
    _write(root / "libexec" / program, _ELF + program.encode())
    _write(
        root / "bin" / program,
        b'#!/bin/bash\nexec "$release_topdir_abs"/libexec/' + program.encode() + b' "$@"\n',
    )


def _environment(root, monkeypatch):
    monkeypatch.syspath_prepend(str(root / "site"))
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setenv("CHIPCOMPILER_OSS_CAD_DIR", str(root / "oss"))
    monkeypatch.setenv("ECC_PLACEOPT_BINARY", str(root / "bin/ecc-placeopt"))
    monkeypatch.setenv("CHIPCOMPILER_KEPLER_FORMAL_ROOT", str(root / "formal"))
    monkeypatch.setenv("KLAYOUT_BIN", str(root / "bin/klayout"))
    monkeypatch.delenv("YOSYS_PLUGINPATH", raising=False)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root = tmp_path / "install"
    ws = Workspace(tmp_path / "project/device")
    ws.directory.mkdir(parents=True)
    for package in ("ecc_tools_bin", "klayout"):
        _write(root / "site" / package / "__init__.py", b"raise AssertionError('no imports')\n")
    _write(root / "site/ecc_tools_bin" / ("ecc_py" + EXTENSION_SUFFIXES[0]))
    _write(root / "site/ecc_tools_bin/lib/libcompiler.so")
    _write(root / "bin/ecc-placeopt")
    _write(root / "share/ecc-placeopt/build-manifest.json", b'{"version":"1.2.3"}')
    _write(root / "lib/ecc-placeopt/libplaceopt.so")
    _write(root / "lib/ecc-placeopt/libsolver.so")
    _wrapped(root / "oss", "yosys")
    _wrapped(root / "oss", "yosys-abc")
    _write(root / "oss/share/yosys/plugins/slang.so")
    _wrapped(root / "formal", "kepler-formal")
    _write(root / "formal/libexec/naja.so")
    _write(root / "formal/lib/libnaja_nl.so")
    _write(root / "bin/klayout")
    _write(root / "lib/klayout/libklayout_db.so.1")
    _write(root / "site/klayout/db.so")
    _environment(root, monkeypatch)

    def no_launch(*_args, **_kwargs):
        pytest.fail("build identification launched a subprocess")

    monkeypatch.setattr(subprocess.Popen, "__init__", no_launch)
    return ws, root


def test_placeopt_version_changes_the_identity(installed, monkeypatch):
    ws, _ = installed
    initial = tool_identity.native_identities(ws, {ToolName.PLACEOPT})[ToolName.PLACEOPT]
    monkeypatch.setattr(
        "chipcompiler.tools.ecc_placeopt.utility.query_version", lambda binary: "1.2.4"
    )
    assert tool_identity.native_identities(ws, {ToolName.PLACEOPT})[ToolName.PLACEOPT] != initial


def test_relocation_and_cache_files_do_not_change_the_build(installed, monkeypatch):
    ws, root = installed
    env = dict(os.environ)
    values = tool_identity.native_identities(ws, _TOOLS | {"unknown"})
    assert set(values) == _TOOLS
    assert all(re.fullmatch("[a-f0-9]{64}", v) for v in values.values())
    assert dict(os.environ) == env and not list(ws.directory.iterdir())
    copy = root.with_name("copy")
    shutil.copytree(root, copy)
    _write(copy / "site/ecc_tools_bin/__pycache__/__init__.pyc", b"local cache")
    _write(copy / "site/ecc_tools_bin-1.dist-info/METADATA", b"Version: changed\n")
    _environment(copy, monkeypatch)
    assert tool_identity.native_identities(ws, _TOOLS) == values


@pytest.mark.parametrize(
    ("tool", "path"),
    [
        ("ecc", "site/ecc_tools_bin/lib/libcompiler.so"),
        ("placeopt", "bin/ecc-placeopt"),
        ("placeopt", "share/ecc-placeopt/build-manifest.json"),
        ("placeopt", "lib/ecc-placeopt/libplaceopt.so"),
        ("yosys", "oss/libexec/yosys"),
        ("yosys", "oss/libexec/yosys-abc"),
        ("yosys", "oss/share/yosys/plugins/slang.so"),
        ("kepler_formal", "formal/libexec/kepler-formal"),
        ("kepler_formal", "formal/lib/libnaja_nl.so"),
        ("klayout", "bin/klayout"),
        ("klayout", "lib/klayout/libklayout_db.so.1"),
        ("klayout", "site/klayout/db.so"),
    ],
)
def test_content_changes_without_a_version_bump_are_visible(installed, tool, path):
    ws, root = installed
    initial = tool_identity.native_identities(ws, {tool})[tool]
    component = root / path
    component.write_bytes(component.read_bytes() + b"\n")
    assert tool_identity.native_identities(ws, {tool})[tool] != initial


@pytest.mark.parametrize(
    "issue",
    ["unknown_launcher", "missing_elf", "missing_abc", "special_file", "linked", "changed"],
)
def test_ambiguous_or_unstable_native_files_omit_only_that_tool(installed, monkeypatch, issue):
    ws, root = installed
    expected = tool_identity.native_identities(ws, {"placeopt"})
    target = root / "oss/libexec/yosys"
    plugin = root / "oss/share/yosys/plugins/slang.so"
    if issue == "unknown_launcher":
        _write(root / "oss/bin/yosys", b"#!/bin/sh\nexec other\n")
    if issue == "missing_elf":
        target.unlink()
    if issue == "missing_abc":
        (root / "oss/libexec/yosys-abc").unlink()
    if issue == "special_file":
        plugin.unlink()
        os.mkfifo(plugin)
    if issue == "linked":
        plugin.unlink()
        plugin.symlink_to(target)
    if issue == "changed":
        read = os.read
        original = target.stat()

        def replace_during_read(fd, size):
            data = read(fd, size)
            if os.path.samestat(os.fstat(fd), original):
                target.unlink()
                _write(target, data)
            return data

        monkeypatch.setattr(os, "read", replace_during_read)
    assert tool_identity.native_identities(ws, {"yosys", "placeopt"}) == expected


def test_bounded_and_scoped_probes(installed, monkeypatch):
    ws, root = installed
    assert not tool_identity.native_identities(ws, set())
    assert not tool_identity.native_identities(Workspace(root), _TOOLS)
    with monkeypatch.context() as guard:
        guard.setattr(tool_identity, "_MAX_BYTES", 16)
        assert not tool_identity.native_identities(ws, _TOOLS)
    with monkeypatch.context() as guard:
        guard.setattr(tool_identity, "_MAX_ENTRIES", 1)
        assert not tool_identity.native_identities(ws, {"placeopt"})
    assert not tool_identity.native_identities(ws, {"unknown"})
