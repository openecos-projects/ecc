"""Content, measurement and execution identities from one committed workspace.

Only recorded facts from this workspace may describe a past run. In particular,
the machine's present ECC installation, PDK and project defaults are irrelevant.
"""

import hashlib
import json
import re
from pathlib import Path

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.measurements import POWER
from chipcompiler.analysis.quality.reader import Workspace, identifier, mapping, records
from chipcompiler.data.workspace.sta_liberty import select_liberty_group, validate_liberty_groups
from chipcompiler.utility.json import JsonObject, finite_number

# Query I/O limits, not engineering thresholds. Partial trees have no identity.
_ORIGIN_LIMIT = 64 * MIB
_ENTRY_LIMIT = 1024
_DIGEST = re.compile("[0-9a-fA-F]{64}")
_COMMIT = re.compile("[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_CORNER = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9_.+-]*(?:/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?")
_REQUIRED = {"design", "inputs", "constraints", "pdk"}
_AXES = _REQUIRED | {"models", "corners", "flow", "tools", "metrics", "activity", "seed"}


def digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _frozen(ws: Workspace) -> tuple[dict, dict]:
    """Hash all frozen inputs, including file lists, not only the top-level RTL."""
    sources: dict[str, str] = {}
    timing: dict[str, str] = {}
    pending = [Path("origin")]
    budget, remaining = _ORIGIN_LIMIT, _ENTRY_LIMIT
    while pending:
        entries = ws.entries(pending.pop(), limit=remaining)
        if entries is None:
            ws.issue("input_tree_unavailable", "origin")
            return {}, {}
        remaining -= len(entries)
        for path, size in entries:
            if size is None:
                pending.append(path)
                continue
            checksum = ws.digest(path, limit=budget) if size <= budget else None
            if not checksum:
                ws.issue("input_digest_unavailable", "origin")
                return {}, {}
            budget -= size
            is_timing = path.suffix in {".sdc", ".tcl"} or path.name.endswith(".timing.toml")
            target = timing if is_timing else sources
            target[path.relative_to("origin").as_posix()] = checksum
    # A list that points at no frozen design file is not evidence of the design.
    if all(Path(name).suffix in {".f", ".flist"} for name in sources):
        sources = {}
    return sources, timing


def _version(*sources: object) -> str | None:
    return next(
        (
            item.strip()
            for item in sources
            if isinstance(item, str) and item.strip().lower() not in {"", "unknown", "n/a"}
        ),
        None,
    )


def _tools(ws: Workspace, params: JsonObject, incomplete: set[str]) -> dict | None:
    started = ws.started
    version = _version(
        started.get("ecc_version"),
        ws.flow.get("ecc_version"),
        params.get("ecc_version"),
        params.get("ECC_VERSION"),
        ws.run_meta.get("runtime_id"),
    )
    commit = _version(ws.flow.get("build_commit"), started.get("build_commit"))
    tools = mapping(ws.flow.get("tools")) or mapping(started.get("tools"))
    used = {step.get("tool") for step in ws.steps if identifier(step.get("tool"))}
    recorded = {f"tool.{tool}": _version(tools.get(tool)) for tool in used}
    if not (version or commit or any(recorded.values())):
        return None
    if not (
        _COMMIT.fullmatch(commit or "")
        and used
        and all(_COMMIT.fullmatch(value or "") for value in recorded.values())
    ):
        incomplete.add("tools")
    return {"ecc": version, "build": commit, **recorded}


def _process(
    spec: JsonObject, bindings: JsonObject, params: JsonObject, incomplete: set[str]
) -> tuple[dict | None, list | None]:
    pdk = spec.get_obj("pdk")
    family = _version(pdk.get("familyId"), params.get("pdk"))
    root = bindings.get_obj("pdk").get_str("root") or params.get_str("pdk_root")
    version = _version(pdk.get("version"), params.get("pdk_version"), params.get("PDK_VERSION"))
    commit = _version(pdk.get("commit"), params.get("pdk_commit"), params.get("PDK_COMMIT"))
    if not _COMMIT.fullmatch(commit or ""):
        incomplete.add("pdk")
    identity = {
        "family": family,
        "mode": pdk.get("mode"),
        "version": version,
        "release": commit or Path(root).name,
    }
    raw = spec.get_obj("parameters").get_list("sta.liberty")
    libraries = records(raw)
    if len(libraries) != len(raw):
        return identity if family else None, None
    models = []
    for library in libraries:
        paths = library.get("path")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
            return identity if family else None, None
        # Keep PDK-relative names portable, preserving load order. Never open
        # paths supplied by the project to reconstruct historical library IDs.
        names = [path.removeprefix(root.rstrip("/") + "/") if root else path for path in paths]
        hashes = library.get("sha256")
        if not (
            isinstance(hashes, list)
            and len(hashes) == len(names)
            and all(isinstance(h, str) and _DIGEST.fullmatch(h) for h in hashes)
        ):
            incomplete.add("models")
        models.append({**library, "path": names})
    return identity if family else None, models or None


def _feature(ws: Workspace, name: str) -> JsonObject:
    step = ws.step(name)
    if not step or not ws.generation_ok(step):
        return JsonObject()
    directory = ws.step_dir(step)
    if directory is None:
        return JsonObject()
    return JsonObject(ws.read_json(directory / "feature" / f"{name}.step.json"))


def _expected_corners(knobs: JsonObject, groups: dict[str, list[str]]) -> list[str]:
    """Resolve configured Liberty/RC pairs using the writer's directory convention."""
    raw = knobs.get_list("sta.liberty")
    libraries = records(raw)
    if len(raw) != len(libraries):
        return []
    names = []
    try:
        validate_liberty_groups(libraries)
        for role, scenarios in groups.items():
            for rc in scenarios:
                library = select_liberty_group(libraries, role, rc)
                if not library or finite_number(library["temperature"]) is None:
                    return []
                path = sta_artifact_directory(".", role, library["temperature"], rc)
                if path is None:
                    return []
                names.append(path.as_posix())
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return []
    return sorted(names)


def _corner_set(sta: JsonObject, knobs: JsonObject, incomplete: set[str]) -> dict | None:
    signoff = sta.get_obj("signoff_metrics")
    coverage = signoff.get_obj("coverage")
    loaded = sta.get_list("loaded_corners")
    names = sorted(name for name in loaded if isinstance(name, str))
    configured = knobs.get_list("sta.signoff")
    if not (configured or names):
        return None
    # Corner order and the identity of the *worst* corner can legitimately
    # change, even when the complete measurement population is the same.
    groups: dict[str, list[str]] = {}
    for group in configured:
        if not mapping(group):
            incomplete.add("corners")
        for role, values in mapping(group).items():
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(rc, str) and rc for rc in values)
            ):
                incomplete.add("corners")
                continue
            groups.setdefault(role, []).extend(values)
    for scenarios in groups.values():
        scenarios.sort()
    summaries = signoff.get_list("corners")
    if (
        not groups
        or not names
        or len(set(names)) != len(loaded)
        or sum(map(len, groups.values())) != len(names)
        or _expected_corners(knobs, groups) != names
        or (
            summaries
            and sorted(JsonObject(row).get_str("sta_corner") for row in summaries) != names
        )
        or coverage.get("status") != "pass"
        or coverage.get_number("expected_count") != len(names)
        or coverage.get_number("available_count") != len(names)
        or coverage.get("missing_count", 0) != 0
        or coverage.get("unparseable_count", 0) != 0
    ):
        incomplete.add("corners")
    return {"configured": groups or None, "loaded": names or None}


def _activity(power: JsonObject, incomplete: set[str]) -> dict | None:
    if not power:
        return None
    context = {key: power.get(key) for key in ("corner", "temp", "rc", "operating_voltage_v")}
    trace = bool(power.get("vcd_used"))
    signature = power.get_str("vcd_sha256") if trace else power.get_str("activity_sha256")
    if None in context.values() or "vcd_used" not in power:
        incomplete.add("activity")
    if not _DIGEST.fullmatch(signature):
        incomplete.add("activity")
        # A known change of trace is a conflict, even if neither trace has
        # archived content hashes. Do not dereference the historical path.
        signature = power.get_str("vcd_used") if trace else ""
    return {**context, "source": "vcd" if trace else "estimated", "identity": signature}


def _emir_qualification(emir: JsonObject) -> dict[str, str]:
    """Unqualified measurements can be displayed, never used as a passing guard."""
    supply = emir.get_obj("supply_coverage")
    total = supply.get_number("total_explicit_supply_power_w")
    complete = (
        emir.get("technology_is_synthetic") is False
        and emir.get("exploratory") is False
        and total is not None
        and total > 0
        and supply.get_number("power_side_analyzed_w") == total
        and supply.get_number("incomplete_supply_power_w") == 0
    )
    if not complete:
        reason = (
            "emir_synthetic" if emir.get("technology_is_synthetic") is True else "emir_unqualified"
        )
        return {key: reason for key in METRIC_REGISTRY if key.startswith("emir_")}
    summary = emir.get_obj("em_summary")
    applicable = summary.get_number("applicable")
    if not applicable or applicable < 0 or summary.get_number("evaluated") != applicable:
        return {"emir_em_violation_count": "emir_unqualified"}
    return {}


def _worst_corners(snapshot: dict) -> dict[str, str]:
    by_metric = {}
    for row in records(snapshot.get("metrics")):
        key, corner = row.get("id"), row.get("corner")
        if (
            isinstance(key, str)
            and key in METRIC_REGISTRY
            and key.startswith("sta_")
            and isinstance(corner, str)
            and 0 < len(corner) <= 128
            and ".." not in corner
            and _CORNER.fullmatch(corner)
            and corner != row.get("scope")
        ):
            by_metric[key] = corner
    return by_metric


def fingerprint(
    ws: Workspace,
    *,
    revisions: dict[str, str] | None = None,
    metric_sources: dict[str, str] | None = None,
) -> dict:
    """Return a bounded, path-free, per-axis identity for comparison and indexing."""
    snapshot = ws.snapshot if ws.snapshot_current else {}
    spec = JsonObject(snapshot.get("workspaceSpec"))
    params = JsonObject(snapshot.get("parameters"))
    design, knobs = spec.get_obj("design"), spec.get_obj("parameters")
    top = _version(design.get("topModule"), params.get("top_module"))
    inputs, timing = _frozen(ws)
    incomplete: set[str] = set()
    pdk, models = _process(spec, JsonObject(snapshot.get("workspaceBindings")), params, incomplete)
    sta = _feature(ws, "sta").get_obj("sta")
    power = _feature(ws, "power_analysis")
    order = [(step["name"], step.get("tool")) for step in ws.steps]
    schema = {
        "report": ws.qor.get("schema_version"),
        "sta": sta.get_obj("signoff_metrics").get("schema_version"),
        "power": power.get_obj("power_summary").get("schema_version"),
    }
    sources = metric_sources or {}
    methods = revisions or {}
    owners = {key: source.partition("/")[0] for key, source in sources.items()}
    if None in schema.values() or any(
        not methods.get(owners[key]) or source.endswith("/unknown")
        for key, source in sources.items()
    ):
        incomplete.add("metrics")
    seeds = {
        key: value
        for key, value in knobs.items()
        if key.rsplit(".", 1)[-1] in {"seed", "random_seed"}
    }
    scenario = _corner_set(sta, knobs, incomplete)
    activity = _activity(power, incomplete)
    denied = _emir_qualification(_feature(ws, "emir").get_obj("emir"))
    if not scenario or "corners" in incomplete:
        denied.update(
            {key: "corners_incomplete" for key in METRIC_REGISTRY if key.startswith("sta_")}
        )
    if (
        not activity
        or "vcd_used" not in power
        or (activity["source"] == "vcd" and "activity" in incomplete)
    ):
        denied.update(
            {
                key: "activity_unverified"
                for key in METRIC_REGISTRY
                if key.startswith("power_analysis_")
            }
        )
        denied[POWER] = "activity_unverified"
    values = {
        "design": [top, design.get("clockPort"), spec.get("inputMode")] if top else None,
        "inputs": inputs or None,
        "constraints": [
            timing,
            params.get("sdc"),
            params.get("frequency_max"),
            knobs.get("design.frequency_mhz"),
        ]
        if timing
        else None,
        "pdk": pdk,
        "models": models,
        "corners": scenario,
        "flow": [order, ws.flow.get("topology"), params.get("_flow")] if order else None,
        "tools": _tools(ws, params, incomplete),
        "metrics": schema if any(schema.values()) else None,
        "activity": activity,
        "seed": seeds,
    }
    generations = {
        step["name"]: step["active_generation_id"]
        for step in ws.steps
        if identifier(step.get("active_generation_id"))
    }
    axes, parts = {}, {}
    for key, value in values.items():
        if value is not None:
            try:
                axes[key] = digest(value)
                if key in {"metrics", "corners", "tools"}:
                    parts[key] = {
                        name: digest(item)
                        for name, item in mapping(value).items()
                        if item is not None
                    }
            except (ValueError, RecursionError):
                ws.issue("invalid_comparison_context", key)
    return {
        "schemaVersion": 1,
        "axes": axes,
        "parts": parts,
        "missing": sorted(_AXES - axes.keys()),
        "incomplete": sorted(incomplete & axes.keys()),
        "corners": _worst_corners(snapshot) if sta else {},
        "unqualified": denied,
        "metricContexts": {
            key: digest([source, methods.get(owners[key])]) for key, source in sources.items()
        },
        "metricProofs": {
            key: digest([step, generations[step]])
            for key, step in owners.items()
            if step in generations
        },
        "proof": digest(generations) if generations else None,
    }


def unavailable(current: dict, sample: dict) -> dict[str, str]:
    """Identify metrics without a common source, revision or measurement basis."""
    before, after = (mapping(item.get("fingerprint")) for item in (current, sample))
    left, right = (mapping(side.get("metricContexts")) for side in (before, after))
    denied = {
        key: reason
        for key, reason in mapping(before.get("unqualified")).items()
        if key in current["metrics"]
    } | mapping(after.get("unqualified"))
    for key in current["metrics"].keys() & sample["metrics"].keys():
        if left.get(key) != right.get(key):
            denied[key] = "metric_context_changed"
    return {key: reason for key, reason in denied.items() if key in sample["metrics"]}


def _coverage_only(left: dict, right: dict, axis: str) -> bool:
    """An unfinished stage has no outcomes, not a conflicting schema or corner."""
    first, second = (mapping(mapping(side.get("parts")).get(axis)) for side in (left, right))
    return bool(
        first
        and second
        and first.keys() != second.keys()
        and all(first[key] == second[key] for key in first.keys() & second.keys())
    )


def match_context(current: dict, reference: dict) -> tuple[str, list[str]]:
    """Do not treat missing-on-both-sides as a match."""
    left, right = (mapping(sample.get("fingerprint")) for sample in (current, reference))
    if any(JsonObject(side).get_number("schemaVersion") != 1 for side in (left, right)):
        return "insufficient", ["fingerprint_version"]
    a, b = mapping(left.get("axes")), mapping(right.get("axes"))
    common = {
        axis
        for axis in _AXES
        if all(isinstance(data.get(axis), str) and _DIGEST.fullmatch(data[axis]) for data in (a, b))
    }
    missing = _AXES - common
    incomplete = {
        axis
        for axis in common
        if any(axis in JsonObject(side).get_list("incomplete") for side in (left, right))
    }
    changed = {
        axis
        for axis in common
        if a[axis] != b[axis] and not (axis in incomplete and _coverage_only(left, right, axis))
    }
    reasons = [f"{axis}_changed" for axis in sorted(changed)]
    reasons.extend(f"{axis}_missing" for axis in sorted(missing))
    reasons.extend(f"{axis}_incomplete" for axis in sorted(incomplete))
    if changed:
        return "incompatible", reasons
    if _REQUIRED & missing:
        return "insufficient", reasons
    first, second = (mapping(side.get("metricContexts")) for side in (left, right))
    if any(first[key] != second[key] for key in first.keys() & second.keys()):
        reasons.append("metric_context_changed")
    if not all(side.get("proof") for side in (left, right)):
        reasons.append("generation_missing")
    if reasons:
        return "observational", reasons
    return "verified", reasons


def compatibility(current: dict, reference: dict) -> str:
    return match_context(current, reference)[0]
