"""Concise evidence, trade-offs and sample counts for terminal reviews."""


def _value(value: object) -> str:
    return "-" if value is None else str(value)


def _resource_rows(history: dict) -> list[str]:
    rows = ["Step                      Median s (n)    RSS p90 MiB (n)   Reference"]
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
        rows.append(f"{step['step']:<25} {seconds:<15} {memory:<17} {source}")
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
    for index, bound in enumerate(data["constraints"]):
        key, unit = bound["metric"], bound["unit"]
        rows.append(f"{key} {bound['operator']} {bound['value']} {unit}  margins")
        for point in data["points"]:
            margin = point["margins"][index]
            value = "-" if margin is None else f"{margin:+.6g} {unit}"
            rows.append(f"  {point['workspaceId']}  {value}  {point['status']}")
    rows.append(f"Next  {data['nextAction']}")
    for trial in data["experiments"]:
        rows.append(
            f"{trial['type']}  {trial['key']}  {trial['from']} -> {trial['to']}  "
            f"observed in {trial['workspaceId']}  repeats={trial['repeats']} "
            f"conflicts={trial['conflicts']}"
        )
        if trial["regressed"]:
            rows.append("  Regressed  " + ", ".join(trial["regressed"]))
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
    time_text = f"{seconds:.2f}" if seconds is not None else "-"
    memory_text = f"{peak:.2f}" if peak is not None else "-"
    rows.append(
        f"Sum of measured step medians (s) {time_text}  Largest step p90 RSS (MiB) {memory_text}"
    )
    for estimate in cost["estimates"]:
        if estimate["sourceIds"]:
            label = "matched" if estimate["matched"] else "historical only"
            rows.append(f"  {estimate['step']}  {label}  {', '.join(estimate['sourceIds'])}")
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
    for item in report["findings"]:
        metric = ""
        if item["metric"] and item["value"] is not None:
            metric = f" {item['metric']}={item['value']} {item['unit']}"
            if item["operator"] and item["threshold"] is not None:
                metric += f" (required {item['operator']} {item['threshold']})"
        lines.append(
            f"[{item['severity']}] {item['step'] or 'workspace'}{metric}  {item['action']}"
        )
        if item["relatedKeys"]:
            lines.append("  Inspect  " + ", ".join(item["relatedKeys"]))
    lines.extend(_resource_rows(history))
    lines.extend(_comparison_rows(report["comparison"]))
    lines.extend(_preview_rows(report["parameters"]["preview"]))
    return "\n".join(lines)
