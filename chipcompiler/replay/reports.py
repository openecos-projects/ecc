"""Adapters for electrical and deliverable results with explicit source units."""

import hashlib
from pathlib import Path

from chipcompiler.replay.storage import current_artifact, read_json
from chipcompiler.tools.ecc.metrics import (
    SPEF_CAPACITANCE_UNIT_TO_FF,
    spef_entry_value,
    spef_unit_scale,
)
from chipcompiler.tools.ecc.spef_io import spef_logical_stem
from chipcompiler.utility.compressed_io import open_text_maybe_gzip


def rcx(path: Path):
    names, items = {}, []
    cap_scale = None
    section, current = "", None
    with open_text_maybe_gzip(path) as stream:
        for line in stream:
            tokens = line.split()
            if not tokens:
                continue
            directive = tokens[0]
            if directive == "*NAME_MAP":
                section = "names"
            elif directive == "*C_UNIT":
                cap_scale = spef_unit_scale(tokens, SPEF_CAPACITANCE_UNIT_TO_FF)
            elif directive == "*D_NET":
                total = spef_entry_value(tokens)
                if total is None or cap_scale is None:
                    raise ValueError("Missing valid SPEF capacitance units or net value")
                name = names.get(tokens[1], tokens[1])
                current = {
                    "label": name,
                    "value": total * cap_scale,
                }
                items.append(current)
                section = ""
            elif directive == "*END":
                current, section = None, ""
            elif section == "names" and directive.startswith("*") and directive[1:].isdigit():
                names[directive] = " ".join(tokens[1:])
            elif directive.startswith("*"):
                section = ""
    return [
        {
            "label": f"{spef_logical_stem(path)} · SPEF extraction",
            "kind": "rcx",
            "unit": "fF",
            "items": items,
            "summary": {
                "reported_nets": len(items),
                "display": (
                    "Extraction result replay on native routed nets; "
                    "display order is not extraction chronology"
                ),
            },
        }
    ]


def formal(path: Path):
    payload = read_json(path, optional_floats=True)
    # Native events carry structured status/coverage; engine-neutral results bind
    # the compared inputs and retain the existing authoritative proven verdict.
    summary = payload.get("metrics", payload)
    return [{"label": "Equivalence result", "kind": "formal", "items": [], "summary": summary}]


def deliverables(step, started_unix_ns, workspace_dir, unavailable):
    items = []
    for kind in ("lef", "lib", "gds"):
        value = getattr(step.output, kind, None)
        if not value:
            continue
        try:
            path = current_artifact(Path(value), started_unix_ns, workspace_dir=workspace_dir)
            if path is None:
                continue
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            items.append(
                {
                    "label": path.name,
                    "details": {"kind": kind, "size": path.stat().st_size, "sha256": digest},
                }
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            unavailable.append(f"{value}: {error}")
    return {
        "label": "Harden deliverables",
        "kind": "artifacts",
        "basis": "final",
        "items": items,
        "summary": {"artifacts": [item["details"] | {"file": item["label"]} for item in items]},
    }
