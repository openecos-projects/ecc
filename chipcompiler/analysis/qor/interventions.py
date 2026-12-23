"""Deterministic lexicographic intervention prioritization (spec §11.4).

Interventions are hypotheses, never promises: every record names its
validation procedure and diagnosis confidence is kept separate from
intervention confidence (C_diagnosis != C_intervention).
"""

from chipcompiler.analysis.qor.models import Intervention
from chipcompiler.data.config_params.capabilities import recommendation_allowed

TIER_1 = "TIER_1_FEASIBILITY"
TIER_2 = "TIER_2_BOTTLENECK"
TIER_3 = "TIER_3_OPPORTUNITY"

_TIER_ORDER = {TIER_1: 0, TIER_2: 1, TIER_3: 2}


def make(
    hypothesis,
    tier,
    confidence="LOW",
    parameter_knob=None,
    validation_procedure=None,
    *,
    rerun_from_step=None,
    param_patch=None,
):
    if parameter_knob and not recommendation_allowed(parameter_knob):
        parameter_knob = None
    return Intervention(
        hypothesis=hypothesis,
        tier=tier,
        confidence=confidence,
        parameter_knob=parameter_knob,
        validation_procedure=validation_procedure,
        rerun_from_step=rerun_from_step,
        param_patch=param_patch,
    )


def prioritize(diagnoses) -> list:
    """Flatten diagnosis interventions under the strict three-tier policy.

    Tier 1 (feasibility blockers) precedes Tier 2 (quality limiters),
    which precedes Tier 3 (optimization opportunities); within a tier,
    the 7-level physical priority tier, parent diagnosis severity, and
    diagnosis id establish a total deterministic order.
    """
    decorated = []
    for diagnosis in diagnoses:
        p_tier = getattr(diagnosis, "priority_tier", 5)
        for intervention in diagnosis.interventions:
            decorated.append(
                (
                    _TIER_ORDER[intervention.tier],
                    p_tier,
                    -diagnosis.severity,
                    diagnosis.diagnosis_id,
                    intervention,
                )
            )
    decorated.sort(key=lambda item: item[:4])
    unique: dict[tuple[str, str, str | None], Intervention] = {}
    for _, _, _, _, item in decorated:
        unique.setdefault((item.tier, item.hypothesis, item.parameter_knob), item)
    return list(unique.values())
