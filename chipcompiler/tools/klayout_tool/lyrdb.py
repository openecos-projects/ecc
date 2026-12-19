"""Pure-Python KLayout ``.lyrdb`` XML report database parser.

Counts actual ``<items>/<item>`` violation entries grouped by ``<category>``
(never ``<categories>/<category>`` rule declarations) and fails closed on
missing, empty, or malformed XML files.
"""

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LyrdbReport:
    """Parsed summary of a KLayout ``.lyrdb`` report database."""

    total_violations: int
    by_category: dict[str, int]
    cell_name: str
    description: str


def _normalize_category(raw: str | None) -> str:
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text or "<uncategorized>"


def parse_lyrdb(path: Path | str, *, expected_top: str | None = None) -> LyrdbReport:
    """Parse a KLayout ``.lyrdb`` XML file and return violation counts by rule.

    Raises ``ValueError`` if the file does not exist, is empty, is not valid
    XML, or is not a ``<report-database>`` document.
    """
    report_path = Path(path)
    if not report_path.is_file():
        raise ValueError(f"lyrdb report not found: {report_path}")
    if report_path.stat().st_size == 0:
        raise ValueError(f"lyrdb report is empty: {report_path}")

    try:
        tree = ET.parse(report_path)
    except (ET.ParseError, OSError) as exc:
        raise ValueError(f"malformed lyrdb XML in {report_path}: {exc}") from exc

    root = tree.getroot()
    if root.tag != "report-database":
        raise ValueError(
            f"unexpected lyrdb root element {root.tag!r} in {report_path}; "
            "expected 'report-database'"
        )

    description = (root.findtext("description") or "").strip()
    if len(root.findall("top-cell")) > 1:
        raise ValueError(f"malformed lyrdb in {report_path}: multiple top-cell elements")
    cell_name = (root.findtext("top-cell") or "").strip()
    if expected_top is not None and root.find("top-cell") is not None and cell_name != expected_top:
        raise ValueError(f"lyrdb top-cell {cell_name!r} does not match expected {expected_top!r}")
    if not cell_name:
        first_cell = root.find("cells/cell/name")
        cell_name = (first_cell.text or "").strip() if first_cell is not None else ""

    by_category: dict[str, int] = {}
    total = 0
    containers = root.findall("items")
    if len(containers) != 1:
        raise ValueError(f"malformed lyrdb in {report_path}: expected one <items> element")
    for item in containers[0].findall("item"):
        category = _normalize_category(item.findtext("category"))
        by_category[category] = by_category.get(category, 0) + 1
        total += 1

    return LyrdbReport(
        total_violations=total,
        by_category=by_category,
        cell_name=cell_name,
        description=description,
    )
