"""Empirical PDK/release priors overlay for ECC QoR evaluation (V5).

Loads optional Schema v1 ``agent_priors.json`` calibration priors from a
workspace parameter (``qor_agent_priors_path``) or environment variable
(``ECC_AGENT_PRIORS_PATH``), validates PDK/ECC fingerprint compatibility,
and falls back safely to builtin ICS55 9T empirical constants whenever no
matching external priors file is available.
"""

from __future__ import annotations

import dataclasses
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.utility.json import finite_number, json_read
from chipcompiler.utility.version import PDK_SCHEMA, build_identity, ecc_version

# Builtin ICS55 9T empirical fallback constants (R1 calibration baseline).
BUILTIN_BASE_GROWTH_FACTOR = 1.170
BUILTIN_WATCH_STD_UT = 0.846
BUILTIN_CLIFF_STD_UT = 0.886
BUILTIN_STD_UT_GUARD = 0.909
BUILTIN_CONGESTION_LIMIT = 0.35
BUILTIN_SETUP_WNS_PERIOD_RATIO_GUARD = -0.25
BUILTIN_MPC66_IO_CELL_EQUIVALENT = 765
BUILTIN_MPC66_MAX_CELLS = 2000
BUILTIN_MPC66_MAX_RECOMMENDED_CORE_UTIL = 0.25

_PDK_MAJOR_V_RE = re.compile(r"(?:^|[^a-z0-9])v(\d+)", re.IGNORECASE)
_LEADING_INT_RE = re.compile(r"^(\d+)")


@dataclasses.dataclass(frozen=True)
class PriorsOverlay:
    """Resolved empirical priors overlay with fingerprint match provenance."""

    source_path: str | None = None
    release_id: str | None = None
    match_level: str = "builtin"  # exact | compatible | mismatched | builtin
    active: bool = False
    base_growth_factor: float = BUILTIN_BASE_GROWTH_FACTOR
    watch_std_ut: float = BUILTIN_WATCH_STD_UT
    cliff_std_ut: float = BUILTIN_CLIFF_STD_UT
    std_ut_guard: float = BUILTIN_STD_UT_GUARD
    congestion_limit: float = BUILTIN_CONGESTION_LIMIT
    setup_wns_period_ratio_guard: float = BUILTIN_SETUP_WNS_PERIOD_RATIO_GUARD
    mpc66_io_cell_equivalent: int = BUILTIN_MPC66_IO_CELL_EQUIVALENT
    mpc66_max_cells: int = BUILTIN_MPC66_MAX_CELLS
    mpc66_max_recommended_core_util: float = BUILTIN_MPC66_MAX_RECOMMENDED_CORE_UTIL
    knob_sensitivities: dict[str, Any] = dataclasses.field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        return {
            "path": self.source_path,
            "release_id": self.release_id,
            "match_level": self.match_level,
            "active": self.active,
        }


def normalize_pdk_major(version: str | None) -> str | None:
    """Extract the PDK major version token from strings like ``ics55-v2`` or ``v2.0.0``."""
    if not isinstance(version, str):
        return None
    text = version.strip()
    if not text:
        return None
    match = _PDK_MAJOR_V_RE.search(text)
    if match:
        return match.group(1)
    match = _LEADING_INT_RE.match(text)
    if match:
        return match.group(1)
    return None


def _normalize_ecc_version(version: str | None) -> str | None:
    if not isinstance(version, str) or not version.strip():
        return None
    raw = version.strip()
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        return raw.lower().replace("-alpha.", "a").replace("-beta.", "b")
    try:
        return str(Version(raw))
    except InvalidVersion:
        return raw.lower().replace("-alpha.", "a").replace("-beta.", "b")


def _positive_float(value: object, default: float) -> float:
    num = finite_number(value)
    return float(num) if num is not None and num > 0 else default


def _finite_float(value: object, default: float) -> float:
    num = finite_number(value)
    return float(num) if num is not None else default


def _positive_int(value: object, default: int) -> int:
    num = finite_number(value)
    if num is None or num <= 0:
        return default
    return int(round(num))


def _match_fingerprint(
    fingerprint: Mapping[str, Any],
    *,
    pdk_id: str | None,
    pdk_version: str | None,
    current_ecc_version: str | None,
    current_build_commit: str | None,
) -> str:
    priors_pdk_id = fingerprint.get("pdk_id")
    priors_pdk_version = fingerprint.get("pdk_version")
    priors_ecc_version = fingerprint.get("ecc_version")
    priors_commit = fingerprint.get("build_commit")

    if (
        isinstance(pdk_id, str)
        and pdk_id.strip()
        and isinstance(priors_pdk_id, str)
        and priors_pdk_id.strip()
        and pdk_id.strip().lower() != priors_pdk_id.strip().lower()
    ):
        return "mismatched"

    cur_major = normalize_pdk_major(pdk_version)
    priors_major = normalize_pdk_major(
        priors_pdk_version if isinstance(priors_pdk_version, str) else None
    )
    if cur_major and priors_major and cur_major != priors_major:
        return "mismatched"

    norm_cur_ver = _normalize_ecc_version(current_ecc_version)
    norm_priors_ver = _normalize_ecc_version(
        priors_ecc_version if isinstance(priors_ecc_version, str) else None
    )
    ver_matches = bool(norm_cur_ver and norm_priors_ver and norm_cur_ver == norm_priors_ver)

    cur_commit = (current_build_commit or "").strip()
    p_commit = priors_commit.strip() if isinstance(priors_commit, str) else ""
    if ver_matches and (not p_commit or not cur_commit or cur_commit == p_commit):
        return "exact"
    return "compatible"


def resolve_priors_path(
    parameters: Mapping[str, Any] | None = None,
    workspace_root: Path | None = None,
) -> Path | None:
    """Resolve the optional agent priors file path from params or environment."""
    raw: object = None
    if isinstance(parameters, Mapping):
        raw = parameters.get("qor_agent_priors_path")
        if not raw:
            nested = parameters.get("qor")
            if isinstance(nested, Mapping):
                raw = nested.get("agent_priors_path")
    if not raw:
        raw = os.environ.get("ECC_AGENT_PRIORS_PATH")
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute() and workspace_root is not None:
        candidate = workspace_root / candidate
    return candidate


def load_priors_overlay(
    parameters: Mapping[str, Any] | None = None,
    *,
    workspace_root: Path | None = None,
    pdk_id: str | None = None,
    pdk_version: str | None = None,
    current_ecc_version: str | None = None,
    current_build_commit: str | None = None,
) -> PriorsOverlay:
    """Load and validate an optional Schema v1 ``agent_priors.json`` overlay."""
    path = resolve_priors_path(parameters, workspace_root)
    if path is None or not path.is_file():
        return PriorsOverlay()

    payload = json_read(path)
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return PriorsOverlay()

    release_id = payload.get("release_id")
    release_str = release_id if isinstance(release_id, str) and release_id.strip() else None

    fingerprint = payload.get("fingerprint")
    fp = fingerprint if isinstance(fingerprint, Mapping) else {}
    resolved_ecc_ver = current_ecc_version if current_ecc_version is not None else ecc_version()
    if current_build_commit is None:
        build_commit, _build_date = build_identity()
    else:
        build_commit = current_build_commit
    resolved_pdk_ver = pdk_version or PDK_SCHEMA

    match_level = _match_fingerprint(
        fp,
        pdk_id=pdk_id,
        pdk_version=resolved_pdk_ver,
        current_ecc_version=resolved_ecc_ver,
        current_build_commit=build_commit,
    )
    active = match_level in ("exact", "compatible")
    if not active:
        return PriorsOverlay(
            source_path=str(path),
            release_id=release_str,
            match_level=match_level,
            active=False,
        )

    inflation = payload.get("inflation_model")
    inflation_map = inflation if isinstance(inflation, Mapping) else {}
    mpc66 = inflation_map.get("mpc66_tiny")
    mpc66_map = mpc66 if isinstance(mpc66, Mapping) else {}
    prune = payload.get("pre_route_prune_gates")
    prune_map = prune if isinstance(prune, Mapping) else {}
    knobs = payload.get("knob_sensitivities")
    knob_map = dict(knobs) if isinstance(knobs, Mapping) else {}

    return PriorsOverlay(
        source_path=str(path),
        release_id=release_str,
        match_level=match_level,
        active=True,
        base_growth_factor=_positive_float(
            inflation_map.get("base_growth_factor"), BUILTIN_BASE_GROWTH_FACTOR
        ),
        watch_std_ut=_positive_float(inflation_map.get("watch_std_ut"), BUILTIN_WATCH_STD_UT),
        cliff_std_ut=_positive_float(inflation_map.get("cliff_std_ut"), BUILTIN_CLIFF_STD_UT),
        std_ut_guard=_positive_float(prune_map.get("std_ut_guard"), BUILTIN_STD_UT_GUARD),
        congestion_limit=_positive_float(
            prune_map.get("congestion_limit"), BUILTIN_CONGESTION_LIMIT
        ),
        setup_wns_period_ratio_guard=_finite_float(
            prune_map.get("setup_wns_period_ratio_guard"),
            BUILTIN_SETUP_WNS_PERIOD_RATIO_GUARD,
        ),
        mpc66_io_cell_equivalent=_positive_int(
            mpc66_map.get("io_buffer_cell_equivalent"), BUILTIN_MPC66_IO_CELL_EQUIVALENT
        ),
        mpc66_max_cells=_positive_int(mpc66_map.get("max_cells"), BUILTIN_MPC66_MAX_CELLS),
        mpc66_max_recommended_core_util=_positive_float(
            mpc66_map.get("max_recommended_core_util"),
            BUILTIN_MPC66_MAX_RECOMMENDED_CORE_UTIL,
        ),
        knob_sensitivities=knob_map,
    )
