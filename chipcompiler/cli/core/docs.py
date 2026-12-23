"""Locate and load the bundled CLI guide documents and examples."""

import sys
import sysconfig
from collections.abc import Iterator
from pathlib import Path

import chipcompiler

GUIDE_STEMS = {
    "config": "ecc-config-ref",
    "ug": "ecc-user-guide",
    "tutorial": "ecc-tutorial",
    "tuning": "project-tuning",
}


class GuideNotFoundError(FileNotFoundError):
    pass


def _data_roots() -> Iterator[Path]:
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        yield Path(bundle_root) / "docs"
        return

    parent = Path(chipcompiler.__path__[0]).resolve().parent
    yield parent / "docs"
    for directory in parent.glob("ecc-*.data"):
        yield directory / "data"
    yield Path(sysconfig.get_path("data"))
    yield Path(sys.prefix)
    # Nix installs lib/pythonX.Y/site-packages and data in a package-specific prefix.
    if parent.name == "site-packages" and parent.parent.parent.name == "lib":
        yield parent.parents[2]


def guides_root() -> Path:
    for root in _data_roots():
        guides = root / "guides"
        if guides.is_dir():
            return guides
        if getattr(sys, "_MEIPASS", None):
            return root
    raise GuideNotFoundError("doc resources not found")


def bundled_example_path(name: str) -> Path:
    for root in _data_roots():
        path = root / "examples" / name / f"{name}.v"
        if path.is_file():
            return path
    raise FileNotFoundError(f"example resource not found: {name}")


def guide_filename(topic: str, lang: str) -> str:
    """The Chinese project tuning guide uses an unsuffixed filename."""
    stem = GUIDE_STEMS[topic]
    if topic == "tuning" and lang == "cn":
        return f"{stem}.md"
    return f"{stem}.{lang}.md"


def load_guide(topic: str, lang: str) -> bytes:
    name = guide_filename(topic, lang)
    path = guides_root() / name
    if not path.is_file():
        raise GuideNotFoundError(f"doc resource not found: {name}")
    return path.read_bytes()
