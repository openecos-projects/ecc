"""Locate Studio's native viewer and render previews from staged design bundles."""

import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path


def viewer_candidates(env: Mapping[str, str]) -> list[tuple[Path, str]]:
    candidates: list[tuple[Path, str]] = []
    explicit = env.get("ECOS_CHIP_VIEWER_BIN", "").strip()
    if explicit:
        candidates.append((Path(explicit).expanduser(), "ECOS_CHIP_VIEWER_BIN"))

    resources = env.get("ECOS_ELECTRON_RESOURCES_PATH", "").strip()
    if resources:
        candidates.append((Path(resources) / "binaries" / "chip-viewer-native", "AppImage"))

    path_viewer = shutil.which("chip-viewer-native", path=env.get("PATH"))
    if path_viewer:
        candidates.append((Path(path_viewer), "PATH"))
    return candidates


def render_thumbnail(bundle: Path, output: Path) -> bool:
    """A standalone CLI can publish without Studio. A configured viewer must work."""
    for viewer, source in viewer_candidates(os.environ):
        if source == "ECOS_CHIP_VIEWER_BIN" or viewer.is_file():
            break
    else:
        return False

    env = os.environ.copy()
    for key in (
        "ELECTRON_RUN_AS_NODE",
        "ELECTRON_NO_ATTACH_CONSOLE",
        "NODE_OPTIONS",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
    ):
        env.pop(key, None)
    env["ECOS_CHIP_VIEWER_CACHE_DIR"] = ""
    subprocess.run([viewer, "--eccdb", bundle, "--write-thumbnail", output], env=env, check=True)
    if not output.is_file() or not output.stat().st_size:
        raise RuntimeError("ChipViewer did not produce a thumbnail")
    return True
