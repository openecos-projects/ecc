"""Content identities of the installed tools selected by this controller.

The worker remains the only process that loads native bindings. Hash the actual
runtime files and known packaged launchers without publishing local paths.
PlaceOpt also reports its runtime version through the installed tool probe.
System libraries, GPU drivers and Torch are outside this identity.
"""

import hashlib
import os
import shutil
import stat
from importlib.machinery import EXTENSION_SUFFIXES, PathFinder
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB, open_directory
from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.models import Workspace

_MAX_BYTES = 384 * MIB  # per tool, including optional KLayout runtime libraries
_MAX_ENTRIES = 4096
_ELF = b"\x7fELF"


class _Build:
    """Stream a length-delimited sequence of logical component names and bytes."""

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.digest = hashlib.sha256()
        self.remaining = _MAX_BYTES
        self.entries = _MAX_ENTRIES

    def file(self, label: str, path: Path) -> bytes:
        """Reject devices, links, oversized files and concurrent replacements."""
        if self.workspace in path.parents or not path.is_absolute():
            raise ValueError("not an installed component")
        with open_directory(Path(path.anchor), path.parent.relative_to(path.anchor)) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            try:
                before = os.fstat(fd)
                size = before.st_size
                if not stat.S_ISREG(before.st_mode) or size > self.remaining:
                    raise ValueError("unbounded component")
                self.remaining -= size
                self.digest.update(label.encode() + b"\0" + size.to_bytes(8, "big"))
                prefix = b""
                while size:
                    block = os.read(fd, min(size, MIB))
                    if not block:
                        raise ValueError("short read")
                    if not prefix:
                        prefix = block[:4096]
                    self.digest.update(block)
                    size -= len(block)
                after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                    raise ValueError("component changed")
                return prefix
            finally:
                os.close(fd)

    def executable(self, label: str, path: Path) -> Path:
        """Recognize a direct ELF or a release wrapper plus the ELF it dispatches."""
        if not path.is_absolute() or not os.access(path, os.X_OK):
            raise ValueError("unresolved command")
        path = path.resolve(strict=True)
        prefix = self.file(label, path)
        if prefix.startswith(_ELF):
            return path
        # Never follow arbitrary paths or evaluate shell code from a launcher.
        # The OSS CAD and Kepler releases dispatch an adjacent libexec binary.
        body = prefix.replace(b'"', b"").replace(b"\\\n", b"").strip()
        tail = b"/libexec/" + path.name.encode() + b" $@"
        if (
            path.parent.name != "bin"
            or not body.startswith(b"#!")
            or body.count(b"\nexec ") != 1
            or not body.endswith((b"$release_topdir_abs" + tail, b"${release_topdir_abs}" + tail))
        ):
            raise ValueError("unverified wrapper")
        target = path.parent.parent / "libexec" / path.name
        if not os.access(target, os.X_OK) or not self.file(label + "/elf", target).startswith(_ELF):
            raise ValueError("unverified wrapper payload")
        return path

    def package(self, label: str, root: Path, *, library_prefix: str | None = None) -> set[str]:
        """Inspect only a selected package, never all of site-packages or PATH."""
        root = root.resolve(strict=True)
        if root == self.workspace or self.workspace in root.parents:
            raise ValueError("workspace-local package")
        native = set()
        pending = [Path(".")]
        while pending:
            folder = pending.pop()
            with open_directory(root, folder) as fd, os.scandir(fd) as entries:
                names: list[tuple[str, bool | str]] = []
                for entry in entries:
                    self.entries -= 1
                    if self.entries < 0:
                        raise ValueError("too many package entries")
                    if entry.name == "__pycache__":
                        continue
                    if library_prefix and not entry.name.startswith(library_prefix):
                        continue
                    if entry.is_symlink():
                        if library_prefix is not None:
                            # Packaged shared-library aliases must resolve to another
                            # member of this same hashed library set.
                            dest = (root / folder / entry.name).resolve(strict=True)
                            if (
                                dest.parent == root / folder
                                and dest.name.startswith(library_prefix)
                                and ".so" in dest.suffixes
                                and dest.is_file()
                            ):
                                names.append((entry.name, dest.name))
                                continue
                        raise ValueError("unexpected link inside package")
                    names.append((entry.name, entry.is_dir(follow_symlinks=False)))
            for name, kind in sorted(names):
                key = folder / name
                if isinstance(kind, str):
                    target = kind.encode()
                    self.digest.update(f"{label}/{key}\0".encode() + len(target).to_bytes(8, "big"))
                    self.digest.update(target)
                    continue
                if kind:
                    pending.append(key)
                    continue
                shared = ".so" in key.suffixes
                if shared or (
                    library_prefix is None and key.suffix in (".py", ".json", ".dat", ".tcl")
                ):
                    prefix = self.file(f"{label}/{key.as_posix()}", root / key)
                    if shared:
                        if not prefix.startswith(_ELF):
                            raise ValueError("invalid native module")
                        native.add(key.as_posix())
        return native


def _module(build: _Build, name: str) -> Path:
    # find_spec on a dotted name may execute its parent. Locate only the
    # top-level package and inspect the native extension as an inert file.
    spec = PathFinder.find_spec(name)
    if not spec or not spec.origin or not spec.submodule_search_locations:
        raise ValueError("unresolved package")
    root = Path(spec.origin).parent
    if not root.is_absolute() or Path(spec.origin).name != "__init__.py":
        raise ValueError("unsupported package layout")
    native = build.package(name, root)
    if not native:
        raise ValueError("no native components")
    if name == "ecc_tools_bin" and not any("ecc_py" + ext in native for ext in EXTENSION_SUFFIXES):
        raise ValueError("missing ECC binding")
    return root


def _resolve(command: list[str], env: dict[str, str]) -> Path:
    selected = shutil.which(command[0], path=env.get("PATH")) if len(command) == 1 else None
    if not selected or not Path(selected).is_absolute():
        raise ValueError("unresolved executable")
    return Path(selected)


def _identify(build: _Build, tool: ToolName) -> None:
    if tool == ToolName.ECC:
        _module(build, "ecc_tools_bin")
    elif tool == ToolName.PLACEOPT:
        from chipcompiler.tools.ecc_placeopt.utility import find_placeopt_binary, query_version

        binary = find_placeopt_binary()
        if binary is None:
            raise ValueError("missing PlaceOpt runtime")
        root = build.executable(tool, binary).parent.parent
        manifest = root / "share/ecc-placeopt/build-manifest.json"
        if os.path.lexists(manifest):
            build.file("manifest", manifest)
        libraries = root / "lib/ecc-placeopt"
        if libraries.is_dir():
            build.package("libraries", libraries, library_prefix="")
        version = query_version(binary).encode()
        build.digest.update(b"version\0" + len(version).to_bytes(8, "big") + version)
    elif tool == ToolName.YOSYS:
        from chipcompiler.tools.yosys.utility import get_yosys_runtime

        command, env = get_yosys_runtime()
        path = build.executable(tool, _resolve(command, env))
        abc = path.with_name("yosys-abc")
        build.executable("abc", abc if abc.exists() else _resolve(["yosys-abc"], env))
        plugins = env.get("YOSYS_PLUGINPATH") or str(path.parent.parent / "share/yosys/plugins")
        if os.pathsep in plugins:
            raise ValueError("ambiguous plugin locations")
        slang = Path(plugins) / "slang.so"
        if os.path.lexists(slang) and not build.file("slang", slang).startswith(_ELF):
            raise ValueError("invalid plugin")
    elif tool == ToolName.KEPLER_FORMAL:
        from chipcompiler.tools.kepler_formal.utility import get_kepler_formal_runtime

        command, env = get_kepler_formal_runtime()
        path = build.executable(tool, _resolve(command, env))
        root = path.parent.parent
        if os.path.lexists(root / "libexec/naja.so"):
            if not build.file("naja", root / "libexec/naja.so").startswith(_ELF):
                raise ValueError("invalid formal binding")
            build.package("naja", root / "lib", library_prefix="libnaja")
    elif tool == ToolName.KLAYOUT:
        from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin

        path = build.executable(tool, resolve_klayout_bin())
        libraries = path.parent.parent / "lib/klayout"
        if libraries.is_dir():
            build.package("layout", libraries, library_prefix="libklayout_")
        package = _module(build, "klayout")
        private = package.parent / "klayout.libs"
        if private.is_dir():
            build.package("bindings", private)
    else:
        raise ValueError("unrecognized build layout")


def native_identities(workspace: Workspace, tools: set[str]) -> dict[str, str]:
    """Return only verifiable tool builds. Unavailable evidence cannot fail a run."""
    if not tools:
        return {}
    try:
        root = Path(workspace.directory).resolve()
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return {}
    result: dict[str, str] = {}
    for tool in ToolName:
        if tool not in tools:
            continue
        try:
            build = _Build(root)
            _identify(build, tool)
            result[tool.value] = build.digest.hexdigest()
        except (ImportError, OSError, RuntimeError, ValueError):
            continue
    return result
