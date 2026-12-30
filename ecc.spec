"""
PyInstaller spec for the ECC CLI.

Build:
    uv run pyinstaller ecc.spec --clean --noconfirm
"""
# ruff: noqa: F821

import os
import sys
import sysconfig
import warnings
from importlib.util import find_spec
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    copy_metadata,
)

from chipcompiler.pyinstaller_utils import (
    collect_package_extension_binaries,
    filter_collected_payloads,
    filter_hiddenimports,
    normalize_python_extension,
)

ECC_DIR = Path(SPECPATH)
HOOKS_DIR = ECC_DIR / "hooks"
CODESIGN_IDENTITY = os.environ.get("APPLE_SIGNING_IDENTITY")
BUNDLE_MODE = os.environ.get("ECOS_PYINSTALLER_MODE", "onedir").strip().lower()
# Do not strip collected third-party ELF libraries. NumPy/OpenBLAS and the
# bundled EDA extensions can lose valid program-header alignment when stripped.
STRIP_BINARIES = False

if BUNDLE_MODE not in {"onedir", "onefile"}:
    raise SystemExit(f"Unsupported ECOS_PYINSTALLER_MODE={BUNDLE_MODE!r}; use onedir or onefile.")

REQUIRED_DISTRIBUTION_METADATA = (
    "ecc",
    "ecc-dreamplace",
    "ecc-tools-bin",
)

ECC_PACKAGE_RESOURCES = (
    "chipcompiler/tools/ecc/configs",
    "chipcompiler/tools/yosys/scripts",
    "chipcompiler/tools/ecc_dreamplace/configs",
    "chipcompiler/tools/ecc_sizer/configs",
)

DREAMPLACE_THIRDPARTY_FILES = (
    "thirdparty/flute/lut.ICCAD2015/POWV9.dat",
    "thirdparty/flute/lut.ICCAD2015/POST9.dat",
)

DOC_GUIDES = (
    "docs/guides/ecc-config-ref.en.md",
    "docs/guides/ecc-config-ref.cn.md",
    "docs/guides/ecc-user-guide.en.md",
    "docs/guides/ecc-user-guide.cn.md",
    "docs/guides/ecc-tutorial.en.md",
    "docs/guides/ecc-tutorial.cn.md",
    "docs/guides/project-tuning.en.md",
    "docs/guides/project-tuning.md",
)

LINUX_RUNTIME_LIBS = (
    "/lib/x86_64-linux-gnu/libgomp.so.1",
    "/lib/x86_64-linux-gnu/libtbb.so.12",
    "/lib/x86_64-linux-gnu/libcairo.so.2",
    "/lib/x86_64-linux-gnu/libX11.so.6",
    "/lib/x86_64-linux-gnu/libxcb.so.1",
    "/lib/x86_64-linux-gnu/libxcb-render.so.0",
    "/lib/x86_64-linux-gnu/libxcb-shm.so.0",
    "/lib/x86_64-linux-gnu/libpng16.so.16",
    "/lib/x86_64-linux-gnu/libfreetype.so.6",
)

XPLACE_RUNTIME_FILES = (
    "cpp_to_py/__init__.py",
    "src/core/dct2_fft2.py",
    "src/core/flute.py",
    "src/core/route_force.py",
    "src/core/torch_dct.py",
    "thirdparty/flute/POST9.dat",
    "thirdparty/flute/POWV9.dat",
    "utils/io_parser.py",
    "utils/logger.py",
)

HIDDENIMPORTS = [
    "numpy",
    "pandas",
    "matplotlib",
    "scipy",
    "torch",
    "pyjson5",
    "yaml",
    "tqdm",
    "klayout",
    "ecc_tools_bin.ecc_py",
    "click",
    "typer",
    "shellingham",
    "shellingham.posix",
    "shellingham.nt",
    "chipcompiler",
    "chipcompiler.cli",
    "chipcompiler.data",
    "chipcompiler.engine",
    "chipcompiler.replay",
    "chipcompiler.tools",
    "chipcompiler.tools.ecc",
    "chipcompiler.tools.ecc.builder",
    "chipcompiler.tools.ecc.runner",
    "chipcompiler.tools.ecc.module",
    "chipcompiler.tools.ecc.eccdb_module",
    "chipcompiler.tools.ecc.execution.extraction",
    "chipcompiler.tools.ecc.execution.database",
    "chipcompiler.tools.ecc.execution.timing",
    "chipcompiler.tools.ecc.route_snapshot",
    "chipcompiler.tools.ecc.execution.parallel",
    "chipcompiler.tools.ecc.macro_placement",
    "chipcompiler.tools.ecc.snapshot",
    "chipcompiler.tools.ecc.clock_tree",
    "chipcompiler.tools.ecc.drc_artifacts",
    "chipcompiler.tools.ecc.sta_parallel",
    "chipcompiler.tools.ecc_dreamplace",
    "chipcompiler.tools.ecc_dreamplace.builder",
    "chipcompiler.tools.ecc_dreamplace.runner",
    "chipcompiler.tools.ecc_dreamplace.module",
    "chipcompiler.tools.yosys",
    "chipcompiler.tools.yosys.builder",
    "chipcompiler.tools.yosys.runner",
    "chipcompiler.tools.yosys.utility",
    "chipcompiler.tools.klayout_tool",
    "chipcompiler.tools.klayout_tool.builder",
    "chipcompiler.tools.klayout_tool.image",
    "chipcompiler.tools.klayout_tool.runner",
    "chipcompiler.tools.klayout_tool.module",
    "chipcompiler.tools.klayout_tool.utility",
    "multiprocessing",
    "multiprocessing.process",
    "multiprocessing.spawn",
    "scipy.special",
    "scipy.linalg",
    "scipy.sparse",
    "matplotlib.backends.backend_agg",
    "numpy.core",
    "numpy.core.multiarray",
    "numpy.core._multiarray_umath",
    "numpy.core.umath",
    "numpy._core._methods",
    "numpy._core.multiarray",
    "numpy.lib.format",
]

EXCLUDES = [
    "tkinter",
    "test",
    "setuptools",
    "_distutils_hack",
    "mypy",
    "pip",
    "pkg_resources",
]


def collect_required_metadata():
    metadata = []
    for dist_name in REQUIRED_DISTRIBUTION_METADATA:
        try:
            metadata.extend(copy_metadata(dist_name))
        except Exception as exc:
            raise SystemExit(
                f"Missing required distribution metadata for '{dist_name}'. "
                "Ensure the locked development environment is installed before packaging."
            ) from exc
    return metadata


def collect_ecc_resources():
    datas = []
    for resource in ECC_PACKAGE_RESOURCES:
        package_name, include_path = resource.split("/", 1)
        collected = collect_data_files(package_name, includes=[include_path])
        if collected:
            datas.extend(collected)
        else:
            warnings.warn(
                f"Required ECC runtime resource was not collected: {resource}",
                stacklevel=2,
            )
    return datas


def collect_dreamplace_thirdparty_files():
    datas = []
    thirdparty_root = ECC_DIR / "chipcompiler" / "thirdparty" / "ecc-dreamplace"
    for relpath in DREAMPLACE_THIRDPARTY_FILES:
        src = thirdparty_root / relpath
        if src.exists():
            datas.append((str(src), str(Path(relpath).parent)))
        else:
            warnings.warn(
                f"DreamPlace thirdparty file not found and will not be bundled: {src}",
                stacklevel=2,
            )
    return datas


def collect_xplace_runtime():
    staged_root = os.environ.get("ECC_XPLACE_ROOT")
    candidates = (
        *((Path(staged_root).expanduser(),) if staged_root else ()),
        Path(sysconfig.get_path("platlib")) / "thirdparty" / "xplace",
        ECC_DIR / "chipcompiler" / "thirdparty" / "ecc-dreamplace" / "thirdparty" / "xplace",
    )
    for root in candidates:
        cpybin = root / "cpp_to_py" / "cpybin"
        if not any(cpybin.glob("gpugr*.so")):
            if staged_root and root == candidates[0]:
                raise RuntimeError(f"No Xplace native build under ECC_XPLACE_ROOT: {root}")
            continue
        datas = []
        binaries = []
        for relpath in XPLACE_RUNTIME_FILES:
            path = root / relpath
            if not path.is_file():
                warnings.warn(
                    f"Xplace runtime file not found and will not be bundled: {path}",
                    stacklevel=2,
                )
                continue
            destination = str(Path("thirdparty/xplace") / Path(relpath).parent)
            datas.append((str(path), destination))
        for path in sorted(cpybin.glob("*.so")):
            binaries.append((str(path), "thirdparty/xplace/cpp_to_py/cpybin"))
        if datas or binaries:
            return datas, binaries
    return [], []


def collect_doc_guides():
    datas = []
    for relpath in DOC_GUIDES:
        src = ECC_DIR / relpath
        if src.is_file():
            datas.append((str(src), "docs/guides"))
        else:
            warnings.warn(
                f"Required ECC runtime resource was not collected: {relpath}",
                stacklevel=2,
            )
    return datas


def collect_platform_runtime_libs():
    if sys.platform.startswith("linux"):
        binaries = []
        for so_path in LINUX_RUNTIME_LIBS:
            if Path(so_path).exists():
                binaries.append((so_path, "."))
            else:
                warnings.warn(
                    f"Optional runtime library not found and will not be bundled: {so_path}",
                    stacklevel=2,
                )
        return binaries
    elif sys.platform == "darwin":  # noqa: SIM114 - keep platform branches explicit.
        return []
    elif sys.platform == "win32":
        return []
    return []


def collect_ecc_tools_payloads():
    # Wheels also contain linker names and fully versioned aliases for these ELF libraries.
    eccdb_libraries = ("libeccdb_core.so", "libeccdb_viewer.so")
    datas, binaries, hiddenimports = collect_all(
        "ecc_tools_bin", exclude_datas=[f"lib/{name}*" for name in eccdb_libraries]
    )
    binaries = [(src, dest) for src, dest in binaries if Path(src).name not in eccdb_libraries]
    binaries.extend(
        collect_dynamic_libs(
            "ecc_tools_bin", search_patterns=["libeccdb_core.so.1", "libeccdb_viewer.so.0"]
        )
    )
    return datas, binaries, hiddenimports


def collect_ecc_tools_extension_binaries():
    module_spec = find_spec("ecc_tools_bin")
    if module_spec is None or module_spec.submodule_search_locations is None:
        return []

    return [
        (normalize_python_extension(source, ECC_DIR / "build" / "native_extensions"), destination)
        for source, destination in collect_package_extension_binaries(
            module_spec.submodule_search_locations,
            "ecc_py*.so",
            "ecc_tools_bin",
        )
    ]


def filter_host_fontconfig(binaries):
    # PyInstaller pulls libfontconfig in as a DT_NEEDED dependency of the
    # bundled libcairo. Do not ship it: a bundled library parses the host's
    # /etc/fonts/conf.d, and version skew against those host configs spams
    # Fontconfig warnings (and breaks the host fc-list binary with symbol
    # errors when the bundle lib dir is on its library search path). The
    # host libfontconfig always matches the host fontconfig data. Applied
    # to the Analysis output, because input-list filtering cannot stop the
    # dependency walk from re-collecting it.
    #
    # Consequence (verified host prerequisite): the bundle keeps libcairo
    # (PyInstaller dependency) and DreamPlace's draw_place_cpp loads
    # fontconfig through it, so a supported host must provide
    # libfontconfig.so.1 itself (any glibc-based distro with fontconfig
    # installed qualifies; a bare container without fontconfig will fail
    # placement with a loader error).
    return [
        entry
        for entry in binaries
        if not any(Path(part).name.startswith("libfontconfig.so") for part in entry[:2])
    ]


def rich_unicode_data_hiddenimports():
    # rich imports its per-Unicode-version cell-width tables dynamically
    # (rich._unicode_data.unicode<N>-<N>-<N>), so PyInstaller's static
    # analysis cannot see them; render-only CJK output needs them at runtime.
    module_spec = find_spec("rich")
    if module_spec is None or module_spec.submodule_search_locations is None:
        return []

    names = []
    for package_root in module_spec.submodule_search_locations:
        data_dir = Path(package_root) / "_unicode_data"
        if data_dir.is_dir():
            names.extend(
                f"rich._unicode_data.{path.stem}" for path in sorted(data_dir.glob("unicode*.py"))
            )
    return names


ecc_datas, ecc_binaries, ecc_hiddenimports = collect_all(
    "chipcompiler", exclude_datas=["thirdparty/**"]
)
ecc_tools_datas, ecc_tools_binaries, ecc_tools_hiddenimports = collect_ecc_tools_payloads()
klayout_datas, klayout_binaries, klayout_hiddenimports = collect_all("klayout")
dreamplace_datas, dreamplace_binaries, dreamplace_hiddenimports = collect_all("dreamplace")
torch_datas, torch_binaries, torch_hiddenimports = collect_all("torch")

datas = []
datas.extend(ecc_datas)
datas.extend(ecc_tools_datas)
datas.extend(klayout_datas)
datas.extend(dreamplace_datas)
datas.extend(torch_datas)
datas.extend(collect_required_metadata())
datas.extend(collect_ecc_resources())
datas.extend(collect_dreamplace_thirdparty_files())
xplace_datas, xplace_binaries = collect_xplace_runtime()
datas.extend(xplace_datas)
datas.extend(collect_doc_guides())
datas.append((str(ECC_DIR / "docs/examples/gcd/gcd.v"), "docs/examples/gcd"))

binaries = []
binaries.extend(ecc_binaries)
binaries.extend(ecc_tools_binaries)
binaries.extend(collect_ecc_tools_extension_binaries())
binaries.extend(klayout_binaries)
binaries.extend(dreamplace_binaries)
binaries.extend(torch_binaries)
binaries.extend(xplace_binaries)
binaries.extend(collect_platform_runtime_libs())
binaries = filter_collected_payloads(binaries)

hiddenimports = []
hiddenimports.extend(HIDDENIMPORTS)
if (ECC_DIR / "chipcompiler" / "_build_info.py").is_file():
    hiddenimports.append("chipcompiler._build_info")
hiddenimports.extend(rich_unicode_data_hiddenimports())
hiddenimports.extend(ecc_hiddenimports)
hiddenimports.extend(ecc_tools_hiddenimports)
hiddenimports.extend(klayout_hiddenimports)
hiddenimports.extend(dreamplace_hiddenimports)
hiddenimports.extend(torch_hiddenimports)
hiddenimports = filter_hiddenimports(hiddenimports)

datas = filter_collected_payloads(datas)

a = Analysis(
    [str(ECC_DIR / "packaging" / "run_ecc.py")],
    pathex=[str(ECC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(HOOKS_DIR)],
    excludes=EXCLUDES,
    noarchive=False,
)

a.binaries = filter_host_fontconfig(a.binaries)

pyz = PYZ(a.pure, a.zipped_data)

if BUNDLE_MODE == "onedir":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="ecc",
        strip=STRIP_BINARIES,
        upx=False,
        console=True,
        codesign_identity=CODESIGN_IDENTITY,
    )

    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=STRIP_BINARIES,
        upx=False,
        name="ecc",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="ecc",
        strip=STRIP_BINARIES,
        upx=True,
        console=True,
        codesign_identity=CODESIGN_IDENTITY,
    )
