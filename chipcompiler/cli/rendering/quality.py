"""Concise evidence, trade-offs and sample counts for terminal reviews."""

# Display order only. The analysis catalog owns units and optimization directions.
_OVERVIEW = (
    "sta_setup_wns",
    "sta_hold_wns",
    "power_analysis_computed_total_uw",
    "active_std_cell_area",
    "die_area",
    "synthesis_cell_area",
    "drc_count",
    "lvs_count",
)


def _value(value: object) -> str:
    return "-" if value is None else str(value)


def _measurement_rows(report: dict) -> list[str]:
    data = report["comparison"]
    units = {row["metric"]: row["unit"] for row in data["catalog"]}
    metrics = report["metrics"]
    keys = list(data["objectives"]) + [row["metric"] for row in data["constraints"]]
    keys.extend(key for key in _OVERVIEW if key in metrics)
    return [
        f"Measured  {key}  {_value(metrics.get(key))} {units[key]}" for key in dict.fromkeys(keys)
    ]


def _amount(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _resource_rows(history: dict) -> list[str]:
    rows = [
        "Step                      Current s   RSS MiB    "
        "Median s (n)    RSS p90 MiB (n)   Reference"
    ]
    for step in history["steps"]:
        elapsed = step["elapsedSeconds"]
        peak = step["peakRssMiB"]
        seconds = f"{elapsed['median']:.2f} ({elapsed['count']})" if elapsed else "-"
        memory = f"{peak['p90']:.2f} ({peak['count']})" if peak else "-"
        source = step["reference"]
        if step["sourceIds"]:
            source += "  " + ", ".join(step["sourceIds"][:3])
            if len(step["sourceIds"]) > 3:
                source += f" +{len(step['sourceIds']) - 3}"
        if step["failed"] or step["excluded"]:
            source += f"  failed={step['failed']} excluded={step['excluded']}"
        current = _amount(step["currentSeconds"])
        rss = _amount(step["currentPeakRssMiB"])
        rows.append(
            f"{step['step']:<25} {current:<11} {rss:<10} {seconds:<15} {memory:<17} {source}"
        )
    return rows


def _comparison_rows(data: dict) -> list[str]:
    rows = []
    if data["baselineId"]:
        rows.append(f"Current minus {data['baselineId']}  {data['match']}")
        if data["reasons"]:
            rows.append("Review  " + ", ".join(data["reasons"]))
    for row in data["deltas"]:
        if row["delta"] is not None and row["delta"] != 0:
            rows.append(f"{row['metric']}  {row['delta']:+.6g} {row['unit']}  {row['trend']}")
    if data["objectives"]:
        rows.append("Objectives  " + ", ".join(data["objectives"]))
        for point in data["points"]:
            if point["pareto"]:
                rows.append(f"Pareto  {point['workspaceId']}  {point['status']}")
    for index, bound in enumerate(data["constraints"]):
        key, unit = bound["metric"], bound["unit"]
        rows.append(f"{key} {bound['operator']} {bound['value']} {unit}  margins")
        for point in data["points"]:
            margin = point["margins"][index]
            value = "-" if margin is None else f"{margin:+.6g} {unit}"
            rows.append(f"  {point['workspaceId']}  {value}  {point['status']}")
    for trial in data["experiments"]:
        rows.append(
            f"{trial['type']}  {trial['key']}  {trial['from']} -> {trial['to']}  "
            f"observed in {trial['workspaceId']}  repeats={trial['repeats']} "
            f"conflicts={trial['conflicts']}"
        )
        if trial["improved"]:
            rows.append("  Improved  " + ", ".join(trial["improved"]))
        if trial["regressed"]:
            rows.append("  Regressed  " + ", ".join(trial["regressed"]))
    return rows


def _tuning_rows(report: dict) -> list[str]:
    tuning = report.get("tuning")
    if tuning is None:
        return [f"Next  {report['comparison']['nextAction']}"]
    rows = [f"Next  {tuning['action']}  ({', '.join(tuning['reasons'])})"]
    winner = tuning["selection"]
    if winner:
        record = next(r for r in report["parameters"]["records"] if r["key"] == winner["key"])
        rows.append(
            f"Preview only  {winner['key']}  {winner['from']} -> {winner['to']}  "
            f"first affected={record['firstAffected']}  "
            f"source={winner['workspaceId'] or winner['source']}"
        )
    # Print the evidence behind the decision once. Keep the long tail in JSON.
    references = [row for row in tuning["references"] if row["reason"] != "same_value"]
    for row in references[:8]:
        origin = row["origin"] or row["workspaceId"] or ""
        count = f" n={row['samples']}" if row["samples"] else ""
        rows.append(
            f"  {row['source']} {origin}{count}  {row['key']}={row['value']}  "
            f"{row['disposition']}  {row['reason']}"
        )
    omitted = max(0, len(references) - 8) + tuning["omitted"]
    if omitted:
        rows.append(f"  Additional references  {omitted}")
    return rows


def _preview_rows(preview: dict) -> list[str]:
    rows = [f"{err['key']}  {err['code']}" for err in preview["errors"]]
    if not preview["valid"] or not preview["changes"]:
        return rows
    rows.append("Preview only  " + (", ".join(preview["affected"]) or "no affected steps"))
    for change in preview["changes"]:
        rows.append(f"  {change['key']}  {change['before']} -> {change['after']}")
    cost = preview["cost"]
    seconds, peak = cost["elapsedSeconds"], cost["peakRssMiB"]
    rows.append(
        f"Sum of measured step medians (s) {_amount(seconds)}  "
        f"Largest step p90 RSS (MiB) {_amount(peak)}"
    )
    for estimate in cost["estimates"]:
        if estimate["sourceIds"]:
            label = "matched" if estimate["matched"] else "historical only"
            rows.append(
                f"  {estimate['step']}  {_amount(estimate['elapsedSeconds'])} s  "
                f"{_amount(estimate['peakRssMiB'])} MiB  {label}  "
                f"{', '.join(estimate['sourceIds'])}"
            )
    if cost["missingSteps"]:
        rows.append(f"Incomplete estimates  {', '.join(cost['missingSteps'])}")
    return rows


def quality_text(report: dict) -> str:
    history = report["history"]
    scope = report["scope"]
    lines = [
        f"Workspace {report['workspaceId']} @ {report['workspaceRevision']}",
        "  ".join(f"{key}={value}" for key, value in report["states"].items()),
        f"Requested {_value(scope['startStep'])} -> {_value(scope['endStep'])}  "
        f"Completed {len(scope['completedSteps'])}/{len(scope['requestedSteps'])}",
        f"History {history['sampled']}/{history['total']}  Index {history['index']['status']}",
    ]
    lines.extend(_measurement_rows(report))
    for item in report["findings"]:
        metric = ""
        if item["metric"] and item["value"] is not None:
            metric = f" {item['metric']}={item['value']} {item['unit']}"
            if item["operator"] and item["threshold"] is not None:
                metric += f" (required {item['operator']} {item['threshold']})"
        lines.append(
            f"[{item['severity']}] {item['step'] or 'workspace'}  "
            f"{item['gate'] or item['code']}{metric}  {item['action']}"
        )
        if item["relatedKeys"]:
            lines.append("  Inspect  " + ", ".join(item["relatedKeys"]))
    lines.extend(_resource_rows(history))
    lines.extend(_comparison_rows(report["comparison"]))
    lines.extend(_tuning_rows(report))
    lines.extend(_preview_rows(report["parameters"]["preview"]))
    return "\n".join(lines)
