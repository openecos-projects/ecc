"""Read the persisted QoR assessment and its committed snapshot projection.

Snapshots contain the engineering facts, including diagnosis identities, but
no copy of the actual patch values. A matching patch is a comparison reference
only. No report-supplied file name, prior, command or procedure is followed.
"""

from datetime import datetime
from pathlib import Path

from chipcompiler.analysis.qor.gate_catalog import WORKSPACE_GATES
from chipcompiler.analysis.qor.models import SUPPORTED_SCORING_ENGINES
from chipcompiler.analysis.qor.schema import FEASIBILITY_STATUSES, GATE_STATES, validate_report
from chipcompiler.data.config_params.capabilities import recommendation_allowed
from chipcompiler.data.config_params.scope import is_step_scoped, split_step_key, step_key
from chipcompiler.data.parameter_schema import lookup_schema, validate_schema_type, validate_value
from chipcompiler.data.step.projection import results_digest
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.parameters import first_parameter_reader

from ..measurements import number
from ..reader import Workspace, identifier, mapping, records, step_identifier
from .options import allowed, same

_SPECS = {spec.id: spec for spec in WORKSPACE_GATES}
_STALE = "qor_stale"
_UNVERIFIED = "qor_unverified"


def _guards(feasibility: dict, scalar: object) -> list[str]:
    """Keep blocking failures even if another part of the report is unusable."""
    status = feasibility.get("status")
    verdict = feasibility.get("verdict")
    failed = status == "PHYSICAL_FAIL" or verdict in ("PHYSICAL_FAIL", "TIMING_FAIL")
    unknown = status == "UNKNOWN" or verdict == "UNKNOWN"
    for gate in records(feasibility.get("gates")):
        key = gate.get("id")
        spec = _SPECS.get(key) if identifier(key) else None
        blocks = gate.get("blocksTapeout", gate.get("blocks_tapeout"))
        if blocks is not True and not (spec and spec.blocks_tapeout):
            continue
        failed |= gate.get("state") == "failed"
        # NOT_VERIFIED includes steps intentionally outside a partial run.
        # Only contradictory or corrupt evidence invalidates other sources.
        unknown |= (
            gate.get("availability") == "corrupt"
            or gate.get("state") not in GATE_STATES
            or status == "PASS"
            and gate.get("state") == "unavailable"
        )
    result = []
    if failed or scalar == "FAIL":
        result.append("gate_blocked")
    if unknown:
        result.append("evidence_conflict")
    return result


def _valid_report(report: dict) -> bool:
    try:
        return type(report.get("schema_version")) is int and not validate_report(report)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False


def _matches(raw: object, **expected: object) -> bool:
    """Compare projected fields without treating a missing key as an explicit null."""
    row = mapping(raw)
    return all(k in row and same(row[k], value) for k, value in expected.items())


def _same_gates(live: dict, frozen: dict) -> bool:
    gates = frozen.get("gates")
    if (
        live["status"] != frozen.get("status")
        or not isinstance(gates, list)
        or not gates
        or len(live["gates"]) != len(gates)
    ):
        return False
    seen = set()
    for gate, saved in zip(live["gates"], gates, strict=True):
        key = gate["id"]
        if (
            not identifier(key)
            or key in seen
            or not _matches(
                saved,
                id=key,
                state=gate["state"],
                stage=gate["stage"],
                metrics=gate["metrics"],
                availability=gate.get("availability"),
                blocksTapeout=gate["blocks_tapeout"],
            )
        ):
            return False
        seen.add(key)
    return True


def _same_diagnoses(report: dict, snapshot: dict) -> bool:
    frozen = snapshot.get("diagnoses")
    if not isinstance(frozen, list) or len(report["diagnoses"]) != len(frozen):
        return False
    for item, saved in zip(report["diagnoses"], frozen, strict=True):
        if not _matches(
            saved,
            diagnosisId=item["diagnosis_id"],
            state=item["state"],
            severity=item["severity"],
            confidence=item["diagnosis_confidence"],
            triggerFeatures=item["trigger_features"],
            affectedDimensions=item["affected_dimensions"],
            interventionConfidence=item.get("intervention_confidence") or "LOW",
        ):
            return False
        interventions = saved.get("interventions")
        if not isinstance(interventions, list) or len(item["interventions"]) != len(interventions):
            return False
        for patch, prior in zip(item["interventions"], interventions, strict=True):
            if not _matches(
                prior,
                parameterKnob=patch.get("parameter_knob"),
                tier=patch["tier"],
                confidence=patch["confidence"],
                hypothesis=patch["hypothesis"],
                validationProcedure=patch.get("validation_procedure"),
            ):
                return False
    return True


def _same_projection(report: dict, snapshot: dict) -> bool:
    """Compare the facts exposed by the current Engineering Snapshot contract."""
    # A different projection version may ascribe different meaning to these fields.
    if type(snapshot.get("schemaVersion")) is not int or snapshot["schemaVersion"] != 1:
        return False
    summary = report["scalar_summary"]
    dimensions = mapping(snapshot.get("qphys"))
    power = report["power"]
    evidence = report["evidence"]
    inflation = report["inflation"]
    if report["profile"] != summary["profile"] or not _matches(
        snapshot,
        scoringEngine=report["scoring_engine"],
        score=summary["score"],
        scalarStatus=summary["status"],
        profile=report["profile"],
    ):
        return False
    if report.get("calibration_preset") != snapshot.get("calibrationPreset"):
        return False
    if not _matches(
        snapshot.get("power"),
        totalUw=power.get("total_uw"),
        budgetUw=power.get("budget_uw"),
        sourceKind=power.get("source_kind"),
        corner=power.get("corner"),
    ) or not _matches(
        snapshot.get("inflation"),
        iPlace=inflation.get("i_place"),
        iRoute=inflation.get("i_route"),
        iTotal=inflation.get("i_total"),
        congestionSeverity=inflation.get("congestion_severity"),
        compatibilityStatus=inflation.get("compatibility_status"),
    ):
        return False
    fields = ("state", "index", "integrity", "coverage", "consistency")
    if not _matches(snapshot.get("evidence"), **{k: evidence.get(k) for k in fields}):
        return False
    if dimensions.keys() != report["qor_record"].keys() or not _same_diagnoses(report, snapshot):
        return False
    for key, dimension in report["qor_record"].items():
        if not isinstance(dimension, dict) or not _matches(
            dimensions.get(key),
            value=dimension.get("value"),
            state=dimension.get("state"),
            featureIds=[f.get("feature_id") for f in records(dimension.get("features"))],
        ):
            return False
    return True


def _timestamp(raw: object) -> float | None:
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
        return moment.timestamp() if moment.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _generation(ws: Workspace, report: dict) -> str | None:
    """A post-run refresh can legitimately follow run.finished_at."""
    root = ws.project.get("root_path")
    locations = {str(ws.path)}
    if isinstance(root, str):
        locations.add(str(Path(root) / ws.workspace_id))
    design = mapping(mapping(ws.snapshot.get("workspaceSpec")).get("design"))
    expected = design.get("name") or mapping(ws.snapshot.get("parameters")).get("design")
    if (
        report["workspace"] not in locations
        or expected
        and report["design"] != expected
        or report["flow_steps"] != {s["name"]: s.get("state") for s in ws.steps}
        or ws.snapshot.get("stalePredecessor")
    ):
        return _STALE
    start = number(ws.run_meta.get("started_at"))
    finish = number(ws.run_meta.get("finished_at"))
    stamp = _timestamp(report["timestamp"])
    if (
        not expected
        or stamp is None
        or start is None
        or finish is None
        or finish < start
        or not ws.steps
        or ws.run_meta.get("state") != "succeeded"
    ):
        return _UNVERIFIED
    digest = ws.flow.get("step_results_digest")
    stored = records(mapping(ws.snapshot.get("flow")).get("steps"))
    if stamp < start or digest != results_digest(ws.steps) or digest != results_digest(stored):
        return _STALE
    for step in ws.steps:
        if step.get("state") == StateEnum.Skipped:
            continue
        if not step.get("active_generation_id") or not ws.generation_ok(step):
            return _UNVERIFIED
        completed = mapping(step.get("resource_observation")).get("finished_at")
        if completed is not None:
            end = _timestamp(completed)
            if end is None:
                return _UNVERIFIED
            if stamp < end:
                return _STALE
    return None


def _trusted_priors(source: dict | None) -> bool:
    if source is None:
        return True  # Optional in the report schema.
    if source["match_level"] == "builtin":
        return not source["active"] and not source.get("path") and not source.get("release_id")
    return (
        source["match_level"] in ("exact", "compatible")
        and source["active"]
        and identifier(source.get("release_id"))
    )


def _single(
    patch: dict, origin: object, catalog: dict, flow: dict[str, str], pdk: str | None
) -> dict | None:
    values = patch["param_patch"]
    if len(values) != 1 or (origin is not None and not identifier(origin)):
        return None
    raw, value = next(iter(values.items()))
    if not isinstance(raw, str) or (not isinstance(value, (str, bool)) and number(value) is None):
        return None
    step, param = split_step_key(raw)
    start = patch.get("rerun_from_step")
    if not identifier(param) or not step_identifier(start) or start not in flow:
        return None
    if step is not None and (not step_identifier(step) or raw != step_key(step, param)):
        return None
    schema = lookup_schema(param)
    if not schema or not schema.in_flow(flow):
        return None
    if step is None and is_step_scoped(schema):
        step = start
    key = step_key(step, param) if step is not None else param
    row = catalog.get(key)
    if not row or row.get("step") != step or patch.get("parameter_knob") not in (None, param, key):
        return None
    # The current reader contract includes shared config fields. A nominal
    # routing setting, for example, may already be read by floorplan.
    first = first_parameter_reader(schema, tuple(flow.items()), step)
    names = tuple(flow)
    if not first or row.get("firstAffected") != first or names.index(first) < names.index(start):
        return None
    # This adapter only exposes PASS reports. Such a report cannot demonstrate
    # the independent final DRC failures required for an area-expansion trial.
    if (
        param == "floorplan.core_util"
        or not recommendation_allowed(key)
        or row.get("outputOnly") is not False
        or row.get("status") in ("unknown", "not_run", "conflict", "drift")
        or not isinstance(row.get("support", {}), dict)
        or mapping(row.get("support")).get("native") == "unsupported"
        or not isinstance(row.get("choices", []), list | tuple)
        or not allowed(row, value)
    ):
        return None
    # Free-form strings in an existing workspace may contain private names or commands.
    # Only a registered enum or a registered default is safe to echo.
    if (
        isinstance(value, str)
        and value != schema.default_for(pdk)
        and value not in (schema.choices_for(pdk) or ())
    ):
        return None
    value, error = validate_schema_type(value, schema)
    if error or validate_value(value, schema, pdk):
        return None
    return {"key": key, "value": value, "origin": origin}


def _references(report: dict, ws: Workspace, parameters: dict) -> tuple[list[dict], list[str]]:
    catalog: dict[str, dict] = {}
    for record in records(parameters.get("records")):
        key = record.get("key")
        if not isinstance(key, str) or key in catalog:
            return [], [_UNVERIFIED]
        catalog[key] = record
    flow = {
        step["name"]: step["tool"]
        for step in ws.steps
        if step.get("state") == StateEnum.Success and step_identifier(step.get("tool"))
    }
    pdk = mapping(ws.snapshot.get("parameters")).get("pdk")
    pdk = pdk if isinstance(pdk, str) else None
    prescriptions = report.get("prescriptions", [])
    edits: list[tuple[object, object, dict]] = [
        (rx["root_cause_code"], rx["root_cause_code"], rx) for rx in prescriptions
    ]
    for diagnosis in report["diagnoses"]:
        cause = diagnosis.get("root_cause_code")
        group = cause or ("diagnosis", diagnosis["diagnosis_id"])
        for item in diagnosis["interventions"]:
            if item.get("param_patch"):
                edits.append((group, cause, item))

    # A legacy diagnosis may repeat only part of a recipe, even under
    # another cause. Check both sources before accepting any single edit.
    coupled = {
        split_step_key(key)[1]
        for _, _, item in edits
        if len(item["param_patch"]) > 1
        for key in item["param_patch"]
        if isinstance(key, str)
    }
    candidates: dict[object, dict | None] = {}
    unverified = False
    for pos, (group, cause, item) in enumerate(edits):
        row = _single(item, cause, catalog, flow, pdk)
        duplicate = pos < len(prescriptions) and group in candidates
        if row and split_step_key(row["key"])[1] in coupled:
            row = None
        if duplicate or candidates.setdefault(group, row) != row:
            candidates[group] = None
            unverified = True
        elif row is None and len(item["param_patch"]) <= 1:
            unverified = True
    rows = [item for item in candidates.values() if item is not None]
    notes = ["qor_coupled_parameters"] if coupled else []
    if unverified:
        notes.append(_UNVERIFIED)
    return rows, notes


def qor_hints(ws: Workspace, parameters: dict) -> tuple[list[dict], list[str]]:
    """Return scalar references and independent guards. Empty parameters request guards only."""
    report = ws.qor
    saved = mapping(ws.snapshot.get("qorSnapshotExtension"))
    if not ws.snapshot_current:
        return [], [_STALE]
    frozen = mapping(saved.get("feasibility"))
    available = (
        saved.get("status") == "available"
        and saved.get("scoringEngine") in SUPPORTED_SCORING_ENGINES
        and frozen.get("status") in FEASIBILITY_STATUSES
    )
    guards = _guards(frozen, saved.get("scalarStatus")) if available else []
    if not _valid_report(report):
        return [], [*guards, _UNVERIFIED]
    live = report["feasibility"]
    current = _guards(live, report["scalar_summary"]["status"])
    if not available or current != guards or not _same_gates(live, frozen):
        if reason := _generation(ws, report):
            return [], [*guards, reason]
        if not available:
            return [], [*current, _UNVERIFIED]
        return [], list(dict.fromkeys([*guards, *current, "evidence_conflict", _STALE]))
    # Historical comparisons need gate facts, never a previous trial's recipes.
    # Keep the conflicting-source checks above even without a current catalogue.
    if guards or not parameters:
        return [], guards
    if not any(rx["param_patch"] for rx in report.get("prescriptions", [])) and not any(
        i.get("param_patch") for d in report["diagnoses"] for i in d["interventions"]
    ):
        return [], []
    if reason := _generation(ws, report):
        return [], [reason]
    if not _same_projection(report, saved):
        return [], [_STALE]
    gate_ids = {gate["id"] for gate in live["gates"]}
    active = {s["name"] for s in ws.steps if s.get("state") == StateEnum.Success}
    required = {g.id for g in WORKSPACE_GATES if not g.only_if_in_flow or g.step in active}
    if (
        not required <= gate_ids
        or live["status"] != "PASS"
        or live.get("verdict") not in (None, "", "PASS")
        or report["evidence"]["state"] not in ("HIGH", "MODERATE")
        or saved.get("scalarStatus") == "NOT_RATED"
        or saved.get("score") is None
        or report.get("config_warnings")
        or not _trusted_priors(report.get("priors_source"))
    ):
        return [], [_UNVERIFIED]
    return _references(report, ws, parameters)
