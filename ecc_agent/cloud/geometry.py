"""Adapt geometry requests to the cloud layout API."""

from ecc_agent.mcp.registry import Arguments, ToolError

from .client import CloudClient, CloudHTTPError


def geometry_probe(client: CloudClient, base: str, args: Arguments) -> object:
    query = args.get("query", "summary")
    if query == "summary":
        snapshots = client.request("GET", base + "/snapshots")
        try:
            meta = client.request("GET", base + "/meta")
        except CloudHTTPError as exc:
            if exc.status != 400:
                raise
            step = _latest_step(snapshots)
            meta = client.request("GET", base + "/meta", query={"step": step}) if step else None
        return {"snapshots": snapshots, "meta": meta}
    if query == "search":
        value = next(
            (args[key] for key in ("name", "netName", "instanceName", "pinName") if key in args),
            None,
        )
        if not value:
            raise ToolError("Provide a name, netName, instanceName, or pinName for layout search")
        return _snapshot_query(client, base, "/search", {"q": value})
    if query == "net":
        name = args.get("netName") or args.get("name")
        if not name:
            raise ToolError("Provide netName or name for a net query")
        return _snapshot_query(client, base, "/net-shapes", {"net": name})
    if query == "point":
        return _hit_test(client, base, args)
    if query == "maps":
        catalog = client.request("GET", base + "/maps")
        if kind := args.get("mapKind"):
            return {"maps": catalog, "data": _map_data(client, base, catalog, kind)}
        return catalog
    return client.request("GET", base + "/" + query)


def _latest_step(catalog: Arguments) -> str | None:
    snapshots = catalog.get("snapshots", [])
    return snapshots[-1]["stepId"] if snapshots else None


def _snapshot_step(client: CloudClient, base: str) -> str:
    catalog = client.request("GET", base + "/snapshots")
    if step := _latest_step(catalog):
        return step
    raise ToolError("No saved layout snapshot")


def _snapshot_query(client: CloudClient, base: str, endpoint: str, query: Arguments) -> object:
    try:
        return client.request("GET", base + endpoint, query=query)
    except CloudHTTPError as exc:
        if exc.status != 400:
            raise
    return client.request(
        "GET", base + endpoint, query={**query, "step": _snapshot_step(client, base)}
    )


def _hit_test(client: CloudClient, base: str, args: Arguments) -> object:
    point = args.get("point", [])
    if len(point) != 2:
        raise ToolError("Point query requires two coordinates")
    x, y = point
    radius = args.get("radius", 0)
    path = base + "/hit-test"
    try:
        return client.request("GET", path, query={"x": x, "y": y, "radius": radius})
    except CloudHTTPError as exc:
        if exc.status != 400:
            raise
    step = _snapshot_step(client, base)
    if "layer" in args:
        layers = [args["layer"]]
    else:
        meta = client.request("GET", base + "/meta", query={"step": step})
        layers = [row["layerId"] for row in meta.get("layers", [])][:32]
    if not layers:
        raise ToolError("Pass a layer ID for this cloud layout's point queries")
    return client.request(
        "GET",
        path,
        query={
            "step": step,
            "x": x,
            "y": y,
            "tolerance": radius,
            "layers": ",".join(map(str, layers)),
        },
    )


def _map_data(client: CloudClient, base: str, catalog: Arguments, kind: str) -> object:
    path = base + "/maps/data"
    try:
        return client.request("GET", path, query={"kind": kind})
    except CloudHTTPError as exc:
        if exc.status != 400:
            raise
    # Older servers select a map by its step, category, and item.
    for category in reversed(catalog.get("categories", [])):
        for item in category.get("items", []):
            if kind in (category["categoryId"], item["file"]):
                return client.request(
                    "GET",
                    path,
                    query={
                        "step": category["stepId"],
                        "category": category["categoryId"],
                        "item": item["file"],
                    },
                )
    raise ToolError(f"No layout map matches {kind}")
