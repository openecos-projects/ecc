"""Workspace macro-location Tcl generation.

``macro_placements`` reads the manual hard-macro placements from the
workspace parameters; ``refresh_generated_macro_location`` renders them
into ``config/macro_location.tcl``; ``prune_macro_location_tcl`` clears a
stale handoff after a committed write emptied the placements;
``parse_macro_location_tcl`` parses a handoff back into placements for
``ecc macro import``. An empty placement list leaves the file untouched on
plain refreshes so the seeded template and the automatic placer's handoff survive
parameter refreshes.
"""

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from chipcompiler.utility.file import file_digest, write_text_atomic
from chipcompiler.utility.json import json_read

if TYPE_CHECKING:
    from .models import Workspace

MACRO_LOCATION_MARKER: Final[str] = "# Auto-generated macro location file"
MACRO_ENGINES: Final[frozenset[str]] = frozenset({"ifp", "placeopt"})

MACRO_ORIENTATIONS: Final[frozenset[str]] = frozenset(
    {"R0", "R90", "R180", "R270", "MX", "MY", "MX90", "MY90"}
)


def macro_engine(workspace: "Workspace") -> str:
    """Return the configured automatic macro placement engine."""
    value = workspace.parameters.data.get("macro", {}).get("engine", "ifp")
    engine = str(value).strip().lower() or "ifp"
    if engine == "dreamplace":
        raise ValueError("macro.engine='dreamplace' was retired; use 'ifp' (default) or 'placeopt'")
    if engine not in MACRO_ENGINES:
        raise ValueError(f"Invalid macro.engine {value!r}, expected one of {sorted(MACRO_ENGINES)}")
    return engine


def macro_placements(workspace: "Workspace") -> list[dict]:
    """Return the manual macro placement entries stored in the parameters."""
    macro = workspace.parameters.data.get("macro", {})
    if not isinstance(macro, dict):
        return []
    placements = macro.get("placements", [])
    return placements if isinstance(placements, list) else []


def manual_placement_required(workspace: "Workspace") -> bool:
    """Return whether the workspace requires hand-placed macro locations."""
    macro = workspace.parameters.data.get("macro", {})
    return isinstance(macro, dict) and macro.get("manual_placement") is True


def ifp_macro_placement_provenance_path(workspace: "Workspace") -> Path | None:
    """Locate the iFP provenance sidecar beside the configured Tcl handoff."""
    target = workspace.config.get("macro_location")
    if not target:
        return None
    path = Path(target)
    return path.with_name(f".{path.name}.ifp_provenance.json")


def _macro_location_sha256(workspace: "Workspace") -> str | None:
    path = Path(workspace.config["macro_location"])
    digest = file_digest(path) if path.is_file() else None
    return digest[0] if digest else None


def record_ifp_macro_placement_provenance(workspace: "Workspace") -> None:
    """Record the SHA-256 digest of the iFP Tcl handoff."""
    sidecar = ifp_macro_placement_provenance_path(workspace)
    if sidecar is None:
        return
    digest = _macro_location_sha256(workspace)
    if digest is not None:
        write_text_atomic(sidecar, json.dumps({"engine": "ifp", "tcl_sha256": digest}))


def clear_ifp_macro_placement_provenance(workspace: "Workspace") -> None:
    """Remove the iFP provenance sidecar."""
    sidecar = ifp_macro_placement_provenance_path(workspace)
    if sidecar is not None:
        sidecar.unlink(missing_ok=True)


def has_valid_ifp_macro_placement_provenance(workspace: "Workspace") -> bool:
    """Check that placement is automatic and the Tcl handoff matches the iFP digest."""
    if manual_placement_required(workspace) or macro_placements(workspace):
        return False
    sidecar = ifp_macro_placement_provenance_path(workspace)
    if sidecar is None:
        return False
    provenance = json_read(sidecar)
    if provenance.get("engine") != "ifp":
        return False
    digest = _macro_location_sha256(workspace)
    return digest is not None and provenance.get("tcl_sha256") == digest


def validate_placements(placements: Sequence[Any]) -> list[str]:
    """Return one error message per invalid placement entry."""
    errors = []
    instances: set[str] = set()
    for index, entry in enumerate(placements):
        if not isinstance(entry, dict):
            errors.append(f"placement #{index + 1} is not an object")
            continue
        instance = entry.get("instance")
        if not isinstance(instance, str) or not instance.strip():
            errors.append(f"placement #{index + 1} has an empty instance name")
        elif any(character.isspace() for character in instance):
            errors.append(f"placement #{index + 1} instance name contains whitespace")
        elif instance in instances:
            errors.append(f"placement #{index + 1} duplicates instance {instance}")
        else:
            instances.add(instance)
        for key in ("x", "y"):
            value = entry.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                errors.append(f"placement #{index + 1} has a non-finite {key} coordinate")
        if entry.get("orientation") not in MACRO_ORIENTATIONS:
            errors.append(
                "placement #{index + 1} orientation must be one of "
                + "/".join(sorted(MACRO_ORIENTATIONS))
            )
    return errors


def _format_coord(value: int | float) -> str:
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def render_macro_location_tcl(placements: list[dict]) -> str:
    """Render the placeInstance handoff consumed by post_floorplan (iFP)."""
    lines = [MACRO_LOCATION_MARKER, ""]
    for entry in placements:
        lines.append(
            "placeInstance {} {} {} {}".format(
                entry["instance"],
                _format_coord(entry["x"]),
                _format_coord(entry["y"]),
                entry["orientation"],
            )
        )
        lines.append(f"setInstancePlacementStatus -status fixed -name {entry['instance']}")
    return "\n".join(lines) + "\n"


def refresh_generated_macro_location(workspace: "Workspace") -> None:
    """Regenerate config/macro_location.tcl from the manual placements."""
    placements = macro_placements(workspace)
    if not placements:
        return

    errors = validate_placements(placements)
    if errors:
        raise ValueError("; ".join(errors))

    target = workspace.config.get("macro_location")
    if not target:
        return
    clear_ifp_macro_placement_provenance(workspace)
    write_text_atomic(Path(target), render_macro_location_tcl(placements))


def prune_macro_location_tcl(workspace: "Workspace") -> None:
    """Drop stale placeInstance lines when the placement set is empty.

    Called after a committed parameter write that rewrote
    ``macro.placements`` so the generated Tcl stays consistent with an empty
    params table (§20.5.4): an existing file is rewritten header-only, a
    missing file stays absent. A non-empty placement set is the refresher's
    job, and the automatic placer's handoff is only ever pruned by a write that
    actually emptied the placements.
    """
    if macro_placements(workspace):
        return
    clear_ifp_macro_placement_provenance(workspace)
    target = workspace.config.get("macro_location")
    if not target:
        return
    path = Path(target)
    if not path.exists():
        return
    write_text_atomic(path, render_macro_location_tcl([]))


def parse_macro_location_tcl(text: str) -> list[dict]:
    """Parse a placeInstance handoff back into placement entries.

    Accepts both ``render_macro_location_tcl`` and ECC ``saveMacroTCL``
    output: comments, blank lines, and ``setInstancePlacementStatus``
    statements are skipped. Any other malformed statement raises so an
    import never records a partial placement set.
    """
    placements: list[dict] = []
    for line in text.splitlines():
        statement = line.strip()
        if (
            not statement
            or statement.startswith("#")
            or statement.startswith("setInstancePlacementStatus")
        ):
            continue
        tokens = statement.split()
        if tokens[0] != "placeInstance" or len(tokens) != 5:
            raise ValueError(f"unsupported macro location statement: {statement}")
        try:
            x = float(tokens[2])
            y = float(tokens[3])
        except ValueError as exc:
            raise ValueError(
                f"non-numeric coordinates in macro location statement: {statement}"
            ) from exc
        placements.append({"instance": tokens[1], "x": x, "y": y, "orientation": tokens[4]})

    errors = validate_placements(placements)
    if errors:
        raise ValueError("; ".join(errors))
    return placements


def manual_macro_location_ready(workspace: "Workspace") -> bool:
    """Return whether the enabled manual-placement gate has a usable handoff."""
    if not macro_placements(workspace):
        return False
    target = workspace.config.get("macro_location")
    if not target:
        return False
    try:
        text = Path(target).read_text(encoding="utf-8")
        return bool(parse_macro_location_tcl(text))
    except (OSError, ValueError):
        return False
