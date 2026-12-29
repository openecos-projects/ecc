import subprocess
import sys
import tomllib
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from chipcompiler.pyinstaller_utils import (
    EXCLUDED_HIDDENIMPORT_PREFIXES,
    collect_package_extension_binaries,
    filter_collected_payloads,
    filter_hiddenimports,
    normalize_python_extension,
)


def test_ecc_tools_editable_import_does_not_rebuild_native_payload():
    config_path = (
        Path(__file__).parents[2] / "chipcompiler" / "thirdparty" / "ecc-tools" / "pyproject.toml"
    )
    if not config_path.is_file():
        pytest.skip("ecc-tools submodule not initialized in this checkout")
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))

    assert config["tool"]["scikit-build"]["editable"]["rebuild"] is False


def test_ecc_tools_native_import_coexists_with_matplotlib():
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "faulthandler",
            "-c",
            "import ecc_tools_bin.ecc_py; import matplotlib.pyplot",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_pyproject_retires_dreamplace_and_torch():
    pyproject = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text("utf-8"))
    deps = pyproject.get("project", {}).get("dependencies", [])
    assert not any(dep.startswith(("ecc-dreamplace", "torch")) for dep in deps)
    assert any(dep.startswith("ecc-tools-bin") for dep in deps)


def test_pyinstaller_payload_filter_excludes_placeopt_thirdparty():
    payloads = [
        (
            "/repo/chipcompiler/thirdparty/ecc-placeopt/app/main.cpp",
            "chipcompiler/thirdparty/ecc-placeopt/app/main.cpp",
            "DATA",
        ),
        (
            "/repo/chipcompiler/tools/ecc_placeopt/configs/defaults/placement.json",
            "chipcompiler/tools/ecc_placeopt/configs/defaults/placement.json",
            "DATA",
        ),
    ]

    assert filter_collected_payloads(payloads) == [payloads[-1]]


def test_collect_package_extension_binaries_checks_sibling_bin(tmp_path):
    package_dir = tmp_path / "ecc_tools_bin"
    package_dir.mkdir()
    extension = tmp_path / "bin" / "ecc_py.cpython-311-x86_64-linux-gnu.so"
    extension.parent.mkdir()
    extension.touch()

    assert collect_package_extension_binaries([package_dir], "ecc_py*.so", "ecc_tools_bin") == [
        (str(extension), "ecc_tools_bin")
    ]


def test_normalize_python_extension_stages_current_abi_link(tmp_path):
    source = tmp_path / "ecc_py.cpython-299-x86_64-linux-gnu.so"
    source.write_bytes(b"native")
    full_tag = next(suffix for suffix in EXTENSION_SUFFIXES if suffix.startswith(".cpython-"))
    build_root = tmp_path / "build"

    normalized = normalize_python_extension(source, build_root)

    assert normalized == build_root / f"ecc_py{full_tag}"
    assert normalized.resolve() == source.resolve()
    assert normalize_python_extension(source, build_root) == normalized
    current_source = tmp_path / f"ecc_py{full_tag}"
    assert normalize_python_extension(current_source, build_root) == current_source


def test_pyinstaller_payload_filter_excludes_oversized_paths():
    payloads = [
        (
            "/repo/chipcompiler/thirdparty/ecc-tools/src/main.cc",
            "chipcompiler/thirdparty/ecc-tools/src/main.cc",
            "DATA",
        ),
        (
            "/repo/chipcompiler/tools/ecc/configs/defaults/cts_ecc.json",
            "chipcompiler/tools/ecc/configs/defaults/cts_ecc.json",
            "DATA",
        ),
    ]

    assert filter_collected_payloads(payloads) == [payloads[-1]]


def test_pyinstaller_payload_filter_excludes_agent_instruction_files():
    payloads = [
        (
            "/repo/chipcompiler/data/flow/AGENTS.md",
            "chipcompiler/data/flow/AGENTS.md",
            "DATA",
        ),
        ("/repo/chipcompiler/data/flow/AGENTS.md", "chipcompiler/data/flow"),
        (
            "/repo/chipcompiler/tools/ecc/configs/defaults/cts_ecc.json",
            "chipcompiler/tools/ecc/configs/defaults/cts_ecc.json",
            "DATA",
        ),
    ]

    assert filter_collected_payloads(payloads) == [payloads[-1]]


def test_pyinstaller_payload_filter_keeps_ecc_tools_python_extension():
    payload = (
        "ecc_tools_bin/ecc_py.cpython-311-x86_64-linux-gnu.so",
        "/repo/chipcompiler/thirdparty/ecc-tools/ecc_tools_bin/"
        "ecc_py.cpython-311-x86_64-linux-gnu.so",
        "EXTENSION",
    )

    assert filter_collected_payloads([payload]) == [payload]


def test_pyinstaller_hiddenimport_filter_has_no_legacy_torch_prefixes():
    assert EXCLUDED_HIDDENIMPORT_PREFIXES == ()
    hiddenimports = [
        "chipcompiler.tools.ecc.builder",
        "chipcompiler.tools.ecc_placeopt.adapter",
    ]
    assert filter_hiddenimports(hiddenimports) == hiddenimports
