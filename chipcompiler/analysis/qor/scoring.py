"""Scalar summary projection and design-intent profiles (spec §9).

Qsummary is a profile-dependent display projection, never an objective
physical truth. The feasibility veto is absolute: a physical signoff
failure forces score 0.0 so that excellent area or power can never mask
an unmanufacturable chip; unevaluated evidence yields NOT_RATED instead
of a fabricated number.
"""

from chipcompiler.analysis.qor.models import ScalarSummary

_BALANCED = "balanced"
_TIMING_CRITICAL = "timing_critical"
_LOW_POWER = "low_power"
_AREA_OPTIMIZED = "area_optimized"

# Dimension weights per design-intent profile (spec Table 5).
PROFILES = {
    _BALANCED: {
        "timing": 0.30,
        "interconnect": 0.25,
        "area": 0.15,
        "power": 0.15,
        "robustness": 0.15,
    },
    _TIMING_CRITICAL: {
        "timing": 0.45,
        "interconnect": 0.20,
        "area": 0.10,
        "power": 0.10,
        "robustness": 0.15,
    },
    _LOW_POWER: {
        "timing": 0.20,
        "interconnect": 0.15,
        "area": 0.15,
        "power": 0.35,
        "robustness": 0.15,
    },
    _AREA_OPTIMIZED: {
        "timing": 0.20,
        "interconnect": 0.25,
        "area": 0.35,
        "power": 0.10,
        "robustness": 0.10,
    },
}

_PHYSICAL_FAIL = "PHYSICAL_FAIL"
_COVERAGE_TOLERANCE = 1e-9

# Core + profile-prioritized dimensions whose weakness (< 60) still caps the
# overall band to ORANGE. Secondary dimensions in [40, 60) only cap to YELLOW
# when core timing and interconnect are both >= 75.
_PROFILE_PRIMARY_DIMS: dict[str, tuple[str, ...]] = {
    _BALANCED: ("timing", "interconnect"),
    _TIMING_CRITICAL: ("timing", "interconnect"),
    _LOW_POWER: ("timing", "interconnect", "power"),
    _AREA_OPTIMIZED: ("timing", "interconnect", "area"),
}


def evaluate_scalar_summary(feasibility, dimensions, profile: str) -> ScalarSummary:
    weights = PROFILES.get(profile, PROFILES[_BALANCED])

    if feasibility.status == _PHYSICAL_FAIL:
        return ScalarSummary(score=0.0, status="FAIL", profile=profile, weights=weights)
    if feasibility.status in ("NOT_VERIFIED", "UNKNOWN"):
        return ScalarSummary(score=None, status="NOT_RATED", profile=profile, weights=weights)

    return _projection(dimensions, profile)


def evaluate_interim_summary(feasibility, dimensions, profile: str) -> ScalarSummary | None:
    if feasibility.status not in ("UNKNOWN", "NOT_VERIFIED"):
        return None
    summary = _projection(dimensions, profile)
    return summary if summary.score is not None else None


def evaluate_quality_potential_summary(
    feasibility, dimensions, profile: str
) -> ScalarSummary | None:
    """Continuous quality projection when blocked by a feasibility veto."""
    if feasibility.status != _PHYSICAL_FAIL:
        return None
    summary = _projection(dimensions, profile)
    return summary if summary.score is not None else None


def _projection(dimensions, profile: str) -> ScalarSummary:
    weights = PROFILES.get(profile, PROFILES[_BALANCED])
    evaluated = {
        key: dimension.value for key, dimension in dimensions.items() if dimension.value is not None
    }
    if not evaluated:
        return ScalarSummary(score=None, status="NOT_RATED", profile=profile, weights=weights)

    # Weights re-normalize over evaluated dimensions so that a missing
    # optional coordinate (e.g. power without a declared budget) cannot
    # silently compress the score scale. The price is that missing evidence
    # can raise the number, so the evaluated weight share is published as
    # ``coverage`` and the band is marked provisional when it is below 1.
    used_weight = sum(weights[key] for key in evaluated)
    if used_weight <= 0:
        return ScalarSummary(score=None, status="NOT_RATED", profile=profile, weights=weights)
    weighted_mean = sum(weights[key] * value for key, value in evaluated.items()) / used_weight
    score = min(100.0, 0.80 * weighted_mean + 0.20 * min(evaluated.values()))
    coverage = min(used_weight / sum(weights.values()), 1.0)
    status = _status(score)
    primary_dims = _PROFILE_PRIMARY_DIMS.get(profile, ("timing", "interconnect"))
    core_strong = (
        evaluated.get("timing", 100.0) >= 75.0 and evaluated.get("interconnect", 100.0) >= 75.0
    )
    primary_weak = any(evaluated.get(key, 100.0) < 60.0 for key in primary_dims)
    secondary_severe = any(
        value < 40.0 for key, value in evaluated.items() if key not in primary_dims
    )
    secondary_moderate = any(
        40.0 <= value < 60.0 for key, value in evaluated.items() if key not in primary_dims
    )

    if any(evaluated.get(key, 100.0) < 40.0 for key in ("timing", "interconnect")):
        status = "RED"
    elif (
        primary_weak or secondary_severe or (secondary_moderate and not core_strong)
    ) and status in (
        "GREEN",
        "YELLOW",
    ):
        status = "ORANGE"
    elif (secondary_moderate and core_strong or coverage < 0.70) and status == "GREEN":
        status = "YELLOW"
    return ScalarSummary(
        score=score,
        status=status,
        profile=profile,
        weights=weights,
        coverage=coverage,
        band_provisional=coverage < 1.0 - _COVERAGE_TOLERANCE,
    )


def _status(score: float) -> str:
    if score >= 90.0:
        return "GREEN"
    if score >= 75.0:
        return "YELLOW"
    if score >= 60.0:
        return "ORANGE"
    return "RED"
