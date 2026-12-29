"""Optional project-local benchmark evidence, separate from QoR's empirical overlay.

The legacy v1 aggregate mixes populations and sometimes metric definitions.
Only its optional paired observations can identify a comparable single edit.
The producer and consumer share the same recorded identities and metric registry.
"""

import hashlib
import json
import re
from pathlib import Path

from packaging.version import Version

from chipcompiler.data.step.projection import is_valid_sha256_hex, results_digest

from ..assessment import Assessment
from ..comparison.experiments import changes, safe_scalar
from ..comparison.goals import trend
from ..comparison.provenance import (
    budget_parameter,
    covered_start,
    digest,
    execution_budget,
    match_context,
    unavailable,
)
from ..files import MIB
from ..measurements import QUALITY_METRICS, measured_number, unit
from ..project import Project
from ..reader import Workspace, identifier, mapping, records
from .options import same

_PRIORS = Path("analysis", "agent_priors.json")
# Read budgets, independent of design size, score or experiment significance.
_LIMIT = 4 * MIB
_MAX_ROWS = 4096
_BUILD = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


def _build(value: object) -> str | None:
    if isinstance(value, str) and _BUILD.fullmatch(value.lower()):
        return value.lower()
    return None


def _version(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= 128:
        try:
            return str(Version(value))
        except ValueError:
            pass
    return None


def release_tool(name: str) -> str:
    # Benchmark release catalogs use package IDs, the ECC flow uses tool IDs.
    name = name.lower().replace("_", "-")
    return "ecc-tools" if name == "ecc" else name


def _identity(data: dict, ws: Workspace) -> dict:
    family = data.get("pdk_id")
    family = family.lower() if identifier(family) else None
    pdk = data.get("pdk_version")
    pdk = pdk.lower() if identifier(pdk) else None
    if family == "unknown":
        family = None
    if pdk == "unknown":
        pdk = None
    if family and pdk:
        pdk = pdk.removeprefix(f"{family}-")
    schema = data.get("tool_identity_schema")
    typed = "tool_identity_schema" in data
    content = type(schema) is int and schema == 1
    native: dict[str, str | None] = {}
    for name, raw in mapping(data.get("tools")).items():
        key = release_tool(name)
        if typed:
            value = _build(raw) if content and is_valid_sha256_hex(raw) else None
        else:
            value = _build(raw) or _version(raw)
        if native.setdefault(key, value) != value:
            native[key] = None
    used = {
        release_tool(step["tool"])
        for step in ws.steps
        if step.get("state") == "Success" and identifier(step.get("tool"))
    }
    identity: dict[str, object] = {
        "ecc_version": _version(data.get("ecc_version")),
        "build_commit": _build(data.get("build_commit")),
        "pdk_id": family,
        "pdk_version": pdk,
        "pdk_marker": _build(data.get("pdk_marker_sha256")),
        "tools": {key: native.get(key) for key in used},
    }
    if typed:
        identity["tool_identity_schema"] = 1 if content else None
    return identity


def _local(ws: Workspace) -> dict:
    spec = mapping(ws.snapshot.get("workspaceSpec"))
    pdk = mapping(spec.get("pdk"))
    start = covered_start(ws) if "execution_budget" in ws.started else ws.started
    process = mapping(start.get("process_identity"))
    marker = process.get("pdk_marker_sha256")
    if (
        type(process.get("schema_version")) is not int
        or process["schema_version"] != 1
        or not is_valid_sha256_hex(marker)
    ):
        marker = None
    tools = {"tools": ws.flow.get("tools") or start.get("tools")}
    if "tool_identity_schema" in start:
        tools = {"tools": start.get("tools"), "tool_identity_schema": start["tool_identity_schema"]}
    return _identity(
        {
            "ecc_version": start.get("ecc_version") or ws.flow.get("ecc_version"),
            "build_commit": ws.flow.get("build_commit") or start.get("build_commit"),
            "pdk_id": pdk.get("familyId"),
            "pdk_version": pdk.get("version"),
            "pdk_marker_sha256": marker or pdk.get("marker_sha256") or pdk.get("commit"),
            **tools,
        },
        ws,
    )


def _bound(workspace: object, flow: dict) -> str | None:
    run, results = flow.get("run_id"), flow.get("step_results_digest")
    if not identifier(workspace) or not identifier(run) or not isinstance(results, str):
        return None
    if not is_valid_sha256_hex(results.removeprefix("sha256:")):
        return None
    return digest([workspace, run, results])


def _conflict(first: dict, second: dict) -> bool:
    # A binary digest is not a git revision, even when their text happens to match.
    if first.get("tool_identity_schema", 0) != second.get("tool_identity_schema", 0):
        return True
    # A new binary receipt must resolve every tool independently. Missing or
    # contradictory local aliases cannot be filled from the release catalog.
    if first.get("tool_identity_schema") == 1 and first["tools"] != second["tools"]:
        return True
    for before, after in ((first, second), (first["tools"], second["tools"])):
        for key, left in before.items():
            if not isinstance(left, dict) and left and after.get(key) and left != after[key]:
                return True
    return False


def _complete(data: dict) -> bool:
    return all(data.values()) and all(data["tools"].values())


def _same_process(ws: Workspace, release: dict) -> bool:
    """A package marker cannot overrule a measured process or model identity."""
    if "process_identity" not in ws.started and "pdk_sha256" not in release:
        return True
    proof = mapping(covered_start(ws).get("process_identity"))
    return all(
        is_valid_sha256_hex(proof.get(key)) and proof[key] == release.get(key)
        for key in ("pdk_sha256", "pdk_marker_sha256")
    )


def _release(ws: Workspace, receipt: dict | None) -> dict | None:
    """A calibration capture may fill missing provenance only for its own run."""
    local = _local(ws)
    if receipt is None:
        return local if _complete(local) else None
    flow = mapping(receipt.get("flow"))
    proof = _bound(ws.workspace_id, ws.flow)
    if (
        not proof
        or _bound(receipt.get("workspace_id"), flow) != proof
        or type(flow.get("returncode")) is not int
        or flow["returncode"] != 0
    ):
        return None
    raw = mapping(receipt.get("release"))
    source = _identity({"pdk_id": local["pdk_id"], **raw}, ws)
    if _conflict(local, source) or not _same_process(ws, raw):
        return None
    data = {k: v or source[k] for k, v in local.items()}
    data["tools"] = {k: v or source["tools"][k] for k, v in local["tools"].items()}
    return data if _complete(data) else None


def _packaged_models(ws: Workspace) -> bool:
    """A release marker cannot establish the identity of an external model."""
    spec = mapping(ws.snapshot.get("workspaceSpec"))
    base = mapping(mapping(ws.snapshot.get("workspaceBindings")).get("pdk")).get("root")
    if mapping(spec.get("pdk")).get("mode") != "default" or not isinstance(base, str):
        return False
    root = Path(base)
    libraries = records(mapping(spec.get("parameters")).get("sta.liberty"))
    if not root.is_absolute() or root.parent == root or not libraries:
        return False
    for lib in libraries:
        for field in ("path", "min_path"):
            paths = lib.get(field, [])
            if not isinstance(paths, list) or any(
                not isinstance(name, str)
                or ".." in Path(name).parts
                or not Path(name).is_relative_to(root)
                for name in paths
            ):
                return False
    return True


def _ready(item: Assessment) -> bool:
    states = item.sample["states"]
    context = item.sample["fingerprint"]
    unresolved = set(context["incomplete"]) - {"activity"}
    if "tool_identity_schema" not in item.ws.started:
        unresolved.discard("tools")
    if "process_identity" not in item.ws.started:
        unresolved.discard("pdk")
        if _packaged_models(item.ws):
            unresolved.discard("models")
    return (
        item.ws.snapshot_current
        and _bound(item.ws.workspace_id, item.ws.flow) is not None
        and item.ws.flow.get("step_results_digest") == results_digest(item.ws.steps)
        and all(identifier(s.get("tool")) for s in item.ws.steps if s.get("state") == "Success")
        and item.settings.complete
        and states.get("execution") == "completed"
        and states.get("gate") in ("passed", "warning")
        and states.get("evidence") == "complete"
        and states.get("delivery") != "blocked"
        and states.get("eligibility") != "excluded"
        and not unresolved
        and not set(context["missing"]) - {"activity"}
    )


def observations(
    control: Assessment,
    variant: Assessment,
    key: str,
    *,
    control_run: dict | None = None,
    variant_run: dict | None = None,
) -> list[dict]:
    """Export measured pairs from the benchmark's controlled experiment groups.

    Never infer a knob from a common leaf or a goal from a correlated metric.
    Non-improving pairs matter too, as counterevidence for a repeated setting.
    """
    before, after = control.sample, variant.sample
    left, right = before["fingerprint"], after["fingerprint"]
    diff = changes(before, after)
    if (
        not key
        or budget_parameter(key)
        or len(diff) != 1
        or key not in (diff[0]["key"], diff[0]["key"].partition(":")[2])
        or diff[0]["baseline"] is None
        or diff[0]["current"] is None
        or left["axes"] != right["axes"]
        or match_context(before, after)[0] not in ("observational", "verified")
    ):
        return []
    old = _release(control.ws, control_run)
    new = _release(variant.ws, variant_run)
    source = _bound(control.ws.workspace_id, control.ws.flow)
    target = _bound(variant.ws.workspace_id, variant.ws.flow)
    budget = execution_budget(control.ws)
    if budget != execution_budget(variant.ws):
        budget = None
    valid = bool(
        source
        and target
        and budget
        and source != target
        and old
        and old == new
        and _ready(control)
        and _ready(variant)
    )
    common = {
        "key": diff[0]["key"],
        "baseline_value": diff[0]["baseline"],
        "value": diff[0]["current"],
        "sample_count": 1,
        "baseline_parameters_digest": digest(control.settings.values),
        "variant_parameters_digest": digest(variant.settings.values),
        "axes": left["axes"],
        "control_run": source,
        "variant_run": target,
        "execution_budget": budget,
        "release_digest": digest(old) if old and old == new else None,
        "pdk_marker": old["pdk_marker"] if old and old == new else None,
        "verified": valid,
    }
    rows = []
    denied = unavailable(before, after)
    for metric in sorted(before["metrics"].keys() & after["metrics"].keys() - denied.keys()):
        if metric not in QUALITY_METRICS or trend(metric, 0) == "unknown":
            continue
        baseline = measured_number(metric, before["metrics"][metric])
        observed = measured_number(metric, after["metrics"][metric])
        context = left["metricContexts"].get(metric)
        first = left["metricProofs"].get(metric)
        second = right["metricProofs"].get(metric)
        if (
            baseline is None
            or observed is None
            or not is_valid_sha256_hex(context)
            or not is_valid_sha256_hex(first)
            or not is_valid_sha256_hex(second)
            or first == second
        ):
            continue
        rows.append(
            {
                **common,
                "metric": metric,
                "unit": unit(metric),
                "baseline": baseline,
                "observed": observed,
                "metric_context": context,
                "control_proof": first,
                "variant_proof": second,
            }
        )
    return rows


def _object(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate prior field")
    return result


def _invalid_number(token: str) -> None:
    raise ValueError("Non-finite benchmark measurement")


def _decision(
    row: dict, current: Assessment, header: dict, metric: str, params: str, local: dict
) -> str:
    """Classify one claimed observation against the active generation."""
    raw = current.sample
    fp = raw["fingerprint"]
    key, value = row.get("key"), safe_scalar(row.get("value"))
    if (
        row.get("verified") is not True
        or type(row.get("sample_count")) is not int
        or row["sample_count"] != 1
        or not isinstance(key, str)
        or budget_parameter(key)
        or value is None
        or safe_scalar(row.get("baseline_value")) is None
        or not all(
            is_valid_sha256_hex(row.get(k))
            for k in (
                "control_run",
                "variant_run",
                "control_proof",
                "variant_proof",
                "metric_context",
            )
        )
        or row["control_run"] == row["variant_run"]
        or row["control_proof"] == row["variant_proof"]
        or row["variant_proof"] == fp["metricProofs"].get(metric)
        or not _build(row.get("pdk_marker"))
    ):
        return "benchmark_unverified"
    release = {**header, "pdk_marker": row["pdk_marker"]}
    if (
        not _complete(release)
        or row.get("release_digest") != digest(release)
        or _conflict(local, release)
        or _conflict(header, release)
    ):
        return "benchmark_unverified"
    observed = measured_number(metric, row.get("observed"))
    baseline = measured_number(metric, row.get("baseline"))
    active = measured_number(metric, raw["metrics"].get(metric))
    if observed is None or baseline is None or active is None:
        return "benchmark_unverified"
    if (
        row.get("axes") != fp["axes"]
        or row.get("unit") != unit(metric)
        or row["metric_context"] != fp["metricContexts"].get(metric)
        or row.get("baseline_parameters_digest") != params
        or key not in current.settings.values
        or not same(row["baseline_value"], current.settings.values[key])
        or same(value, row["baseline_value"])
        or row.get("variant_parameters_digest") != digest({**current.settings.values, key: value})
    ):
        return "benchmark_incompatible"
    # A benchmark receipt cannot fill in a different project's missing build.
    # For its original control, bind to both the run ledger and this measurement.
    this_run = _bound(current.ws.workspace_id, current.ws.flow)
    same_run = row["control_run"] == this_run
    same_measurement = row["control_proof"] == fp["metricProofs"].get(metric)
    if (
        row["variant_run"] == this_run
        or (same_measurement and baseline != active)
        or (same_run and not same_measurement)
        or (not _complete(local) and not (same_run and same_measurement))
    ):
        return "benchmark_unverified"
    if not all(trend(metric, observed - old) == "improved" for old in (baseline, active)):
        return "no_improvement"
    return "benchmark_matched"


def _match(document: dict, current: Assessment, comparison: dict) -> tuple[list[dict], list[str]]:
    origin = document.get("release_id")
    if (
        type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
        or not identifier(origin)
    ):
        return [], ["benchmark_unverified"]
    local = _local(current.ws)
    header = _identity(mapping(document.get("fingerprint")), current.ws)
    if _conflict(local, header):
        return [], ["benchmark_incompatible"]
    ext = mapping(mapping(document.get("extensions")).get("project_tuning"))
    rows = ext.get("observations")
    if (
        type(ext.get("schema_version")) is not int
        or ext["schema_version"] != 1
        or ext.get("release_id") != origin
        or not identifier(ext.get("analysis_version"))
        or not is_valid_sha256_hex(ext.get("data_digest"))
        or not is_valid_sha256_hex(ext.get("policy_digest"))
        or not is_valid_sha256_hex(ext.get("evidence_digest"))
        or not isinstance(rows, list)
        or not 0 < len(rows) <= _MAX_ROWS
        or len(records(rows)) != len(rows)
    ):
        return [], ["benchmark_unverified"]
    try:
        checksum = digest({k: v for k, v in ext.items() if k != "evidence_digest"})
    except (RecursionError, ValueError):
        return [], ["benchmark_unverified"]
    if checksum != ext["evidence_digest"]:
        return [], ["benchmark_unverified"]
    targets = comparison.get("objectives")
    if not targets:
        return [], ["objective_missing"]
    if not isinstance(targets, list) or len(targets) != 1 or comparison.get("constraints"):
        return [], ["benchmark_constraints_unknown"]
    metric = targets[0]
    rows = [row for row in rows if row.get("metric") == metric]
    if not rows:
        return [], ["benchmark_incompatible"]
    fp = current.sample["fingerprint"]
    budget = execution_budget(current.ws)
    if not budget:
        return [], ["benchmark_budget_unverified"]
    if not _same_process(current.ws, mapping(document.get("fingerprint"))):
        return [], ["benchmark_incompatible"]
    if (
        not isinstance(metric, str)
        or metric not in QUALITY_METRICS
        or trend(metric, 0) == "unknown"
        or not _ready(current)
        or not is_valid_sha256_hex(fp["metricProofs"].get(metric))
        or metric in fp["unqualified"]
    ):
        return [], ["benchmark_unverified"]
    params = digest(current.settings.values)
    reasons: set[str] = set()
    groups: dict[tuple[str, str], dict] = {}
    runs: dict[str, str] = {}
    measurements: dict[str, tuple] = {}
    for row in rows:
        if not row.get("execution_budget"):
            status = "benchmark_budget_unverified"
        elif digest(row["execution_budget"]) != digest(budget):
            status = "benchmark_incompatible"
        else:
            status = _decision(row, current, header, metric, params, local)
        reasons.add(status)
        if status not in ("benchmark_matched", "no_improvement"):
            continue
        # A shared control can support several trials. For this metric a run
        # still has one generation and each generation only one measured value.
        for side, config, result in (
            ("control", params, row["baseline"]),
            ("variant", row["variant_parameters_digest"], row["observed"]),
        ):
            run, proof = row[f"{side}_run"], row[f"{side}_proof"]
            claim = (config, result)
            if (
                runs.setdefault(run, proof) != proof
                or measurements.setdefault(proof, claim) != claim
            ):
                return [], ["benchmark_conflict"]
        key, value = row["key"], row["value"]
        group = groups.setdefault(
            (key, digest(value)), {"value": value, "positive": set(), "negative": set()}
        )
        vote = "positive" if status == "benchmark_matched" else "negative"
        group[vote].add(row["variant_proof"])
    hints = []
    for (key, _), group in sorted(groups.items()):
        if group["positive"] and group["negative"]:
            return [], ["benchmark_conflict"]
        if group["positive"]:
            hints.append(
                {
                    "key": key,
                    "value": group["value"],
                    "origin": origin,
                    "samples": len(group["positive"]),
                }
            )
    if hints:
        return hints, ["benchmark_matched"]
    for reason in ("no_improvement", "benchmark_budget_unverified", "benchmark_unverified"):
        if reason in reasons:
            return [], [reason]
    return [], ["benchmark_incompatible"]


def benchmark_hints(
    project: Project, current: Assessment, comparison: dict
) -> tuple[list[dict], list[str], str | None]:
    """Inspect exactly one project artifact. Never follow environment or workspace paths."""
    if current.ws.path.parent != project.path or current.ws.workspace_id not in project.workspaces:
        return [], ["benchmark_incompatible"], None
    if any(
        entry.get("workspace_id") == _PRIORS.parent.name
        for entry in records(project.document.get("workspaces"))
    ):
        return [], [], None
    raw = project.read_bytes(_PRIORS, limit=_LIMIT)
    if raw is None:
        reason = ["benchmark_unverified"] if project._stat(_PRIORS) is not None else []
        return [], reason, None
    checksum = hashlib.sha256(raw).hexdigest()
    try:
        document = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_number)
    except (ValueError, RecursionError):
        return [], ["benchmark_unverified"], checksum
    hints, reasons = _match(mapping(document), current, comparison)
    return hints, reasons, checksum
