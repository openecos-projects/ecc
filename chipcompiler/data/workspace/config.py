#!/usr/bin/env python

"""Workspace configuration persistence: ``home/params.toml``.

The workspace's resolved configuration snapshot lives in TOML so a workspace
is self-describing in the same vocabulary as the project-level ``ecc.toml``.
JSON remains the format for machine state (``flow.json``, checklist,
metrics); this module owns the human-facing configuration file only.

Layout::

    schema_version = 4   (required; every other version is rejected)
    [design]   name / top / clock_port / frequency_mhz
    [pdk]      name / root (absolute) / config (workspace-relative)
    [flow]     preset = "rtl2gds"  OR  start = "...", end = "..."
               skip_steps = [...]  (optional, normalized)
               no_clock = true / false  (optional, explicit or inferred)
    [params]   flat snake_case parameters; nested dicts map to subtables;
               identity mirrors are reconstructed on load, not persisted;
               [params.step_params.<step>] holds per-step DreamPlace values
"""

import logging
import os
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import tomli_w

from ..schema_versions import (
    PARAMS_TOML,
    SCHEMA_VERSION_FIELD,
    SUPPORTED_SCHEMA_VERSIONS,
    ensure_supported_schema_version,
)

logger = logging.getLogger(__name__)

WORKSPACE_CONFIG_FILENAME = "params.toml"

#: The schema_version written into new home/params.toml documents.
WORKSPACE_CONFIG_SCHEMA_VERSION = SUPPORTED_SCHEMA_VERSIONS[PARAMS_TOML]

_IDENTITY_FIELDS = ("pdk", "design", "top_module", "clock")

# param key -> TOML section key, for [design] and [pdk]. The persisted TOML
# keeps identity fields in these human-facing sections; loading reconstructs
# the canonical flat keys for the runtime parameter payload.
_DESIGN_SECTION_KEYS = {
    "design": "name",
    "top_module": "top",
    "clock": "clock_port",
    "frequency_max": "frequency_mhz",
}
_PDK_SECTION_KEYS = {
    "pdk": "name",
    "pdk_root": "root",
    "pdk_config": "config",
}


class WorkspaceConfigError(ValueError):
    """Invalid ``home/params.toml`` content (parse failure or rule violation)."""


class WorkspaceFlowTargetError(ValueError):
    """Invalid ``[flow]`` section in a workspace configuration."""


def workspace_config_path(workspace_dir: str | Path) -> Path:
    return Path(workspace_dir) / "home" / WORKSPACE_CONFIG_FILENAME


def is_workspace_config(path: str | Path) -> bool:
    """True when *path* names the current workspace config file."""
    return Path(path).name == WORKSPACE_CONFIG_FILENAME


def parameters_have_chip_identity(data: object) -> bool:
    """Return True when parameters still carry chip identity fields."""
    if not isinstance(data, dict):
        return False
    # Rewrap to a plain dict: isinstance narrowing alone leaves dict[Never]
    # keys under ty, which rejects every .get call below.
    payload: dict = dict(data)
    for key in _IDENTITY_FIELDS:
        if str(payload.get(key, "")).strip():
            return True
    die = payload.get("die")
    if isinstance(die, dict):
        try:
            area = float(die.get("area") or 0)
        except (TypeError, ValueError):
            area = 0.0
        if area > 0:
            return True
    return False


#: The ``[flow]`` keys that shape the steps of a flow target besides its
#: preset or range; each rides along wherever the target is persisted.
FLOW_POLICY_KEYS = ("skip_steps", "lec_engine", "insert_steps", "no_clock", "klayout_signoff")


def validate_flow_config(flow: object) -> dict:
    """Validate a ``[flow]`` section; return it as a plain dict.

    Raises WorkspaceFlowTargetError on any rule violation: ``preset`` mixed
    with ``start``/``end``, only one of ``start``/``end``, unknown step
    names, ``start`` positioned after ``end`` in the canonical chain, an
    invalid ``skip_steps`` or ``insert_steps`` list, an invalid ``no_clock``
    or ``klayout_signoff`` flag, or an unknown ``lec_engine``. ``skip_steps`` is stored normalized
    (canonical step values in canonical chain order) and ``insert_steps`` too
    (canonical inserted names, ordered by the step they follow); an explicit
    empty list round-trips as ``[]`` and an absent key stays absent.
    ``no_clock`` round-trips as a boolean and folds its effective steps into
    the persisted skip policy; ``klayout_signoff`` round-trips as a boolean and
    decides whether the post-harden KLayout steps are folded into it.
    ``lec_engine`` is stored normalized; an absent key stays absent.
    """
    if flow is None:
        return {}
    if not isinstance(flow, dict):
        raise WorkspaceFlowTargetError(f"[flow] must be a table, not {type(flow).__name__}")
    section: dict = dict(flow)
    preset = section.get("preset")
    start = section.get("start")
    end = section.get("end")
    if preset is not None and (start is not None or end is not None):
        raise WorkspaceFlowTargetError("[flow] preset cannot be combined with start/end")
    if (start is None) != (end is None):
        raise WorkspaceFlowTargetError("[flow] start and end must be set together")
    if preset is None and start is None and not any(key in section for key in FLOW_POLICY_KEYS):
        return {}

    result: dict = {}
    from chipcompiler.data.flow.selection import (
        resolve_klayout_signoff,
        resolve_no_clock,
        resolve_skip_steps,
    )

    try:
        no_clock = resolve_no_clock(section).enabled
        klayout_signoff = resolve_klayout_signoff(section)
    except ValueError as exc:
        raise WorkspaceFlowTargetError(f"[flow] {exc}") from None
    if "no_clock" in section:
        result["no_clock"] = no_clock
    if "klayout_signoff" in section:
        result["klayout_signoff"] = klayout_signoff
    if "skip_steps" in section or no_clock:
        try:
            result["skip_steps"] = list(resolve_skip_steps(section))
        except ValueError as exc:
            raise WorkspaceFlowTargetError(f"[flow] {exc}") from None
    if "lec_engine" in section:
        from chipcompiler.data.types import LECEngineEnum

        try:
            result["lec_engine"] = LECEngineEnum.from_value(section["lec_engine"]).value
        except ValueError as exc:
            raise WorkspaceFlowTargetError(f"[flow] {exc}") from None
    if "insert_steps" in section:
        from chipcompiler.data.flow.insertion import resolve_insert_steps

        try:
            result["insert_steps"] = list(
                resolve_insert_steps({"insert_steps": section["insert_steps"]})
            )
        except ValueError as exc:
            raise WorkspaceFlowTargetError(f"[flow] {exc}") from None
    if preset is None and start is None:
        # A policy-only section (FLOW_POLICY_KEYS without a flow target).
        return result
    if preset is not None:
        if not isinstance(preset, str) or not preset.strip():
            raise WorkspaceFlowTargetError(f"[flow] preset must be a non-empty string: {preset!r}")
        flow_range_for_preset(preset)  # raises on unknown presets
        from chipcompiler.data.flow.plan import flow_target, preset_chain

        # The preset's target is its last step that is not an inserted check
        # (synthesis_lec ends with lec@synthesis, which skipping Synthesis
        # drops too); its first step may be skipped, the declared inputs then
        # stand in for it.
        target = flow_target(preset_chain(preset))
        if target in set(result.get("skip_steps") or ()):
            raise WorkspaceFlowTargetError(
                f"[flow] {target!r} ends the {preset!r} preset and cannot be skipped; "
                f"remove it from skip_steps (for example skip_steps = []) or pick "
                f"another preset"
            )
        result["preset"] = preset
        return result

    from chipcompiler.data.flow.definition import rtl2gds_step_names

    canonical_names = list(rtl2gds_step_names())
    normalized: dict[str, str] = {}
    for key, value in (("start", start), ("end", end)):
        if not isinstance(value, str):
            raise WorkspaceFlowTargetError(f"[flow] {key} must be a string: {value!r}")
        # Workspace files carry canonical step names only; display-name
        # aliases are translated at the manifest/adapter boundary, never here.
        if value not in canonical_names:
            raise WorkspaceFlowTargetError(f"[flow] unknown step name: {value!r}")
        normalized[key] = value
    excluded = set(result.get("skip_steps") or ())
    for key in ("start", "end"):
        if normalized[key] in excluded:
            raise WorkspaceFlowTargetError(
                f"[flow] {normalized[key]!r} is skipped by skip_steps and cannot "
                f"bound the flow range; remove it from skip_steps or pick another "
                f"boundary"
            )
    if canonical_names.index(normalized["start"]) > canonical_names.index(normalized["end"]):
        raise WorkspaceFlowTargetError(
            f"[flow] start {normalized['start']!r} is after end {normalized['end']!r}"
        )
    result.update(normalized)
    return result


def flow_range_for_preset(preset: str, *, klayout_signoff: bool = False) -> tuple[str, str]:
    """(first, last) canonical step names of a named preset.

    The ``rtl2gds`` preset runs on to the post-harden KLayout steps with
    *klayout_signoff*.
    """
    from chipcompiler.data.flow import selection

    steps = selection.preset_flow(preset, klayout_signoff=klayout_signoff)
    if steps is None:
        raise WorkspaceFlowTargetError(f"unknown flow preset: {preset}")
    if not steps:
        raise WorkspaceFlowTargetError(f"flow preset has no steps: {preset}")

    first, last = steps[0][0], steps[-1][0]
    return (
        str(first),
        str(last),
    )


def flow_range_of(flow: dict) -> tuple[str, str] | None:
    """(start, end) canonical names for a validated [flow] section."""
    flow = validate_flow_config(flow)
    if "preset" in flow:
        return flow_range_for_preset(
            flow["preset"], klayout_signoff=flow.get("klayout_signoff") is True
        )
    if "start" not in flow:
        return None
    return (flow["start"], flow["end"])


def _contiguous_range(chain: list[str], first: str, last: str) -> list[str]:
    """Chain names from *first* to *last* inclusive."""
    return chain[chain.index(first) : chain.index(last) + 1]


def flow_steps_in_range(start: str, end: str) -> list[str]:
    """Canonical step names from *start* to *end* inclusive."""
    from chipcompiler.data.flow.definition import rtl2gds_step_names

    try:
        return _contiguous_range(list(rtl2gds_step_names()), start, end)
    except ValueError as exc:
        raise WorkspaceFlowTargetError(f"flow range outside the canonical chain: {exc}") from exc


def flow_section_from_flow_config(
    flow_config: dict | None,
    *,
    materials: Mapping[str, object] | None = None,
) -> dict:
    """Derive the [flow] section (start/end canonical form) from a flow_config.

    Uses the same selection resolution as the flow.json seeding, so both
    stores always describe the same contiguous range. A declared
    policy (``FLOW_POLICY_KEYS``) rides along normalized; an undeclared one
    stays absent so the code default keeps applying. Supplied clock materials
    persist an inferred enabled no-clock decision with the target, making a
    reload independent of the original project materials.
    Returns {} when the flow_config does not select steps.
    """
    if not isinstance(flow_config, dict) or not flow_config:
        return {}

    from chipcompiler.data.flow.selection import resolve_no_clock

    try:
        decision = resolve_no_clock(flow_config, materials=materials)
    except ValueError as exc:
        raise WorkspaceFlowTargetError(f"[flow] {exc}") from None
    if "no_clock" not in flow_config and decision.enabled:
        flow_config = {**flow_config, "no_clock": True}

    # A preset-shaped flow_config selects the preset's canonical range.
    if "preset" in flow_config and "start_step" not in flow_config and "steps" not in flow_config:
        section: dict = {"preset": flow_config["preset"]}
        section.update({key: flow_config[key] for key in FLOW_POLICY_KEYS if key in flow_config})
        return validate_flow_config(section)

    from chipcompiler.data.flow.selection import _canonical_rtl2gds_flow_entries

    selected, _degraded = resolve_flow_selection(
        flow_config,
        _canonical_rtl2gds_flow_entries(klayout_signoff=flow_config.get("klayout_signoff") is True),
    )
    if not selected:
        return {}

    # Names are already canonical here; validate to keep the contract explicit.
    section = {"start": selected[0], "end": selected[-1]}
    section.update({key: flow_config[key] for key in FLOW_POLICY_KEYS if key in flow_config})
    return validate_flow_config(section)


def _split_payload(data: dict) -> dict[str, Any]:
    """Split a canonical flat parameter payload into the TOML section shape."""
    params = dict(data)
    design = {
        section_key: params.pop(section_key)
        for section_key in _DESIGN_SECTION_KEYS.values()
        if section_key in params
    }
    for param_key, section_key in _DESIGN_SECTION_KEYS.items():
        value = params.pop(param_key, None)
        if section_key not in design and value is not None:
            design[section_key] = value

    pdk = {}
    for param_key, section_key in _PDK_SECTION_KEYS.items():
        value = params.pop(param_key, None)
        if value is not None:
            pdk[section_key] = value
    return {"design": design, "pdk": pdk, "params": params}


def _merge_payload(sections: dict[str, Any]) -> dict:
    """Inverse of _split_payload: flatten TOML sections back to one dict."""
    for name in ("params", "design", "pdk"):
        section = sections.get(name)
        if section is not None and not isinstance(section, dict):
            raise WorkspaceConfigError(f"[{name}] must be a table, not {type(section).__name__}")
    params = dict(sections.get("params") or {})
    design = sections.get("design") or {}
    pdk = sections.get("pdk") or {}

    for param_key, section_key in _DESIGN_SECTION_KEYS.items():
        value = design.get(section_key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip() and param_key in params:
            continue
        params[param_key] = value

    for param_key, section_key in _PDK_SECTION_KEYS.items():
        value = pdk.get(section_key)
        if value is not None and (str(value or "").strip() or param_key not in params):
            params[param_key] = value

    return params


def _decode_workspace_config(path: Path, workspace_dir: str | Path) -> dict:
    """Decode and validate one workspace config document.

    Shared by load_workspace_config (canonical location) and the staged
    current config: TOML parse, [flow] validation with ledger
    fallback, payload merge, and workspace-relative pdk_config resolution.
    Raises WorkspaceConfigError on TOML parse failure and
    WorkspaceFlowTargetError on [flow] rule violations.
    """
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise WorkspaceConfigError(f"workspace config parse failure: {path}: {exc}") from exc

    # A config from a newer ECC (schema_version newer than supported) is
    # rejected with path and version, never parsed past this point.
    ensure_supported_schema_version(PARAMS_TOML, path, raw)

    flow = validate_flow_config(raw.get("flow"))
    if not flow:
        # A hand-broken file without [flow] derives its target from the
        # persisted execution ledger (first and last step names).
        flow = _derive_flow_from_ledger(workspace_dir)
    payload = _merge_payload(raw)

    pdk_config = payload.get("pdk_config")
    if isinstance(pdk_config, str) and pdk_config and not os.path.isabs(pdk_config):
        payload["pdk_config"] = str(Path(workspace_dir) / pdk_config)

    payload["_flow"] = flow
    return payload


def load_workspace_config(workspace_dir: str | Path) -> dict:
    """Load ``home/params.toml`` as a canonical flat parameter payload.

    The returned dict always carries a ``_flow`` entry with the validated
    ``[flow]`` section (empty dict when absent). ``pdk_config`` is resolved
    against the workspace directory when stored workspace-relative.

    Raises WorkspaceConfigError on TOML parse failure and
    WorkspaceFlowTargetError on ``[flow]`` rule violations.
    """
    return _decode_workspace_config(workspace_config_path(workspace_dir), workspace_dir)


def ledger_flow_section(names: list[str]) -> dict:
    """The (unvalidated) [flow] section describing a ledger's step names.

    Its range runs from the first to the last chain step; the inserted steps
    (``lec@cts``) are its ``insert_steps``, since an inserted name never
    bounds a range.
    """
    from chipcompiler.data.flow.insertion import parse_inserted_step

    chain = [name for name in names if parse_inserted_step(name) is None]
    inserted = [name for name in names if parse_inserted_step(name) is not None]
    if not chain:
        return {}
    section: dict = {"start": chain[0], "end": chain[-1]}
    if inserted:
        section["insert_steps"] = inserted
    return section


def _derive_flow_from_ledger(workspace_dir: str | Path) -> dict:
    """The [flow] section implied by the persisted flow.json, or {}."""
    from chipcompiler.utility import json_read

    data = json_read(Path(workspace_dir) / "home" / "flow.json")
    if not isinstance(data, dict):
        return {}
    steps = data.get("steps", [])
    if not isinstance(steps, list):
        return {}
    names = [
        step["name"]
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("name"), str) and step["name"]
    ]
    section = ledger_flow_section(names)
    if not section:
        return {}
    try:
        return validate_flow_config(section)
    except WorkspaceFlowTargetError:
        return {}


def _drop_null_values(value: Any, *, _path: str = "") -> Any:
    """Drop JSON null values TOML cannot serialize, logging each removal.

    Invalid persisted payloads may carry ``null``; a write
    blocked on it must not leave the workspace permanently unwritable —
    absent beats null here (a parameter that cannot round-trip would
    otherwise read back as a different value anyway).
    """
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if item is None:
                logger.warning("dropping null value at %s%s during TOML render", _path, key)
                continue
            result[key] = _drop_null_values(item, _path=f"{_path}{key}.")
        return result
    if isinstance(value, list):
        result = []
        for index, item in enumerate(value):
            if item is None:
                logger.warning("dropping null element at %s[%d] during TOML render", _path, index)
                continue
            result.append(_drop_null_values(item, _path=f"{_path}[{index}]."))
        return result
    return value


def render_workspace_config(
    workspace_dir: str | Path,
    data: dict,
    flow: dict | None = None,
) -> bytes:
    """Render the workspace configuration TOML document.

    ``pdk_config`` values inside the workspace are stored
    workspace-relative; *flow* is validated — and its normalized form
    (e.g. canonical ``skip_steps``) — is what gets rendered.
    """
    normalized_flow = validate_flow_config(flow) if flow else None
    workspace_root = Path(workspace_dir).resolve()

    payload = _drop_null_values(dict(data))
    pdk_config = payload.get("pdk_config")
    if isinstance(pdk_config, str) and pdk_config and os.path.isabs(pdk_config):
        resolved = Path(pdk_config).resolve()
        if resolved.is_relative_to(workspace_root):
            payload["pdk_config"] = str(resolved.relative_to(workspace_root))

    sections = _split_payload(payload)
    document: dict[str, Any] = {
        SCHEMA_VERSION_FIELD: WORKSPACE_CONFIG_SCHEMA_VERSION,
        "design": sections["design"],
        "pdk": sections["pdk"],
    }
    if normalized_flow:
        document["flow"] = dict(normalized_flow)
    document["params"] = sections["params"]
    return tomli_w.dumps(document).encode("utf-8")


def _unlink_best_effort(path: Path) -> None:
    """Remove a temporary config candidate, best-effort.

    A failed cleanup must never abort the caller: the fallback contract
    (normalized in-memory copy, retry on next open) does not depend on
    the temp file being gone.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("failed to remove temporary config candidate %s: %s", path, exc)


def _stage_config_bytes(target: Path, content: bytes) -> Path | None:
    """Write and fsync content at a temp path next to target (not installed)."""
    from chipcompiler.utility.file import default_file_mode, ensure_user_rw_mode

    tmp_path = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        existing_mode = target.stat().st_mode if target.exists() else None
        target_mode = (
            ensure_user_rw_mode(existing_mode) if existing_mode is not None else default_file_mode()
        )
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=target.parent,
            delete=False,
            prefix=f".{target.name}.",
            suffix=".tmp",
        ) as f:
            tmp_path = Path(f.name)
            f.write(content)
            f.flush()
            os.fchmod(f.fileno(), target_mode)
            os.fsync(f.fileno())
        return tmp_path
    except OSError:
        logger.warning("failed to write workspace config: %s", target)
        if tmp_path is not None:
            _unlink_best_effort(tmp_path)
        return None


def save_workspace_config(
    workspace_dir: str | Path,
    data: dict,
    flow: dict | None = None,
) -> bool:
    """Write the workspace configuration atomically (tmp + rename).

    Invalid [flow] sections raise WorkspaceFlowTargetError before anything
    is written; unserializable payloads and filesystem failures return
    False.
    """
    if flow:
        validate_flow_config(flow)
    try:
        content = render_workspace_config(workspace_dir, data, flow)
    except (TypeError, ValueError) as exc:
        # Payload values tomli_w cannot serialize (for example null).
        logger.warning("failed to render workspace config for %s: %s", workspace_dir, exc)
        return False

    workspace_real = Path(workspace_dir).resolve()
    home_spelled = workspace_real / "home"
    if home_spelled.is_symlink() or (home_spelled / WORKSPACE_CONFIG_FILENAME).is_symlink():
        # A symlinked config target (leaf or its home parent) would redirect
        # the staged replace onto whatever it points at (potentially outside
        # the workspace): refuse instead of overwriting a file we do not own.
        logger.warning(
            "refusing to write workspace config through a symlinked path: %s",
            home_spelled / WORKSPACE_CONFIG_FILENAME,
        )
        return False
    target = (home_spelled / WORKSPACE_CONFIG_FILENAME).resolve()
    tmp_path = _stage_config_bytes(target, content)
    if tmp_path is None:
        return False
    try:
        os.replace(tmp_path, target)
        return True
    except OSError:
        logger.warning("failed to write workspace config: %s", target)
        _unlink_best_effort(tmp_path)
        return False


def resolve_flow_selection(
    flow_config: dict,
    canonical_steps: list[tuple[str, str, str]],
) -> tuple[list[str], bool]:
    """Canonical step names selected by *flow_config*, widened to a range.

    Returns (names, degraded): an explicit non-contiguous selection degrades
    to the contiguous first..last range with a log note, so the execution
    ledger and the persisted flow target can never contradict each other.
    """
    from chipcompiler.data.flow.selection import _selected_dynamic_flow_step_names

    selected_names = _selected_dynamic_flow_step_names(flow_config, canonical_steps)
    if not selected_names:
        return ([], False)

    canonical_names = [name for name, _tool, _state in canonical_steps]
    contiguous = _contiguous_range(canonical_names, selected_names[0], selected_names[-1])
    if contiguous == selected_names:
        return (contiguous, False)

    logger.warning(
        "non-contiguous flow steps %s degraded to contiguous range %s..%s",
        selected_names,
        selected_names[0],
        selected_names[-1],
    )
    return (contiguous, True)
