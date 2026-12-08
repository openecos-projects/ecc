"""Deterministic ICS55 9T exploration over reviewed, catalogued physical knobs."""

from ecc_agent.mcp.registry import Arguments, ToolError

from .managed import select

_GRID = {
    "floorplan.core_util": ("pre_floorplan", (0.45, 0.5, 0.55, 0.6, 0.4, 0.35)),
    "placement:place.target_density": ("placement", (0.55, 0.6, 0.65, 0.5, 0.7, 0.45)),
    "cts.skew_bound": ("cts", (0.06, 0.07, 0.09, 0.1, 0.05, 0.08)),
}


def plan_space(catalog: object, steps: dict, args: Arguments, diagnosis: object) -> list[dict]:
    start, end = args.get("from", "synthesis"), args.get("to", "sta")
    names = list(steps)
    if start not in names or end not in names or names.index(start) > names.index(end):
        raise ToolError("Requested tuning range is absent or reversed in the baseline flow")
    rows = {r["param"]: r for r in catalog if "param" in r} if isinstance(catalog, list) else {}
    keys = list(_GRID)
    categories = (
        {r.get("bottleneckCategory") for r in diagnosis.get("staAttribution", [])}
        if isinstance(diagnosis, dict)
        else set()
    )
    if args.get("objective") == "timing" or categories & {"clock_skew", "hold_violation"}:
        keys.reverse()
    elif "interconnect_dominated" in categories:
        keys.insert(0, keys.pop(1))
    choices = []
    for i in range(6):
        for key in keys:
            owner, values = _GRID[key]
            if key not in rows or owner not in names[names.index(start) : names.index(end) + 1]:
                continue
            value = values[i]
            bounds = rows[key].get("range")
            if isinstance(bounds, list) and not bounds[0] <= value <= bounds[1]:
                continue
            if value != rows[key].get("value"):
                choices.append({key: value})
    if not choices:
        raise ToolError("No supported ICS55 tuning parameters in the selected catalog and range")
    return choices


def proposals(session: Arguments) -> list[dict]:
    seen = [c["params"] for r in session["rounds"] for c in r["candidates"]]
    result = []
    for change in session["_choices"]:
        params = {**session["effectiveParams"], **change}
        if params not in seen and params not in result:
            result.append(params)
    return select(session, result, session["budget"]["candidatesPerRound"])


def assignments(params: Arguments) -> list[str]:
    if not params or any(
        key not in _GRID or value not in _GRID[key][1] for key, value in params.items()
    ):
        raise ToolError("Invalid tuning parameters")
    return [f"{key}={value}" for key, value in params.items()]
