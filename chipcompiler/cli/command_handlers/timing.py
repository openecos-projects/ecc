"""One ephemeral Yosys mapping followed by post-synthesis STA."""

import tempfile
import time
from pathlib import Path

from chipcompiler.cli.project.config import _resolve_path
from chipcompiler.cli.project.timing_inputs import effective_timing_input
from chipcompiler.tools.ecc.estimation import worker
from chipcompiler.tools.ecc.estimation.constraints import constraints
from chipcompiler.tools.ecc.estimation.reports import read_results
from chipcompiler.tools.yosys.area.memory import Limits
from chipcompiler.utility.path import require_path

from .area import map_design, project_inputs, publish, resource_usage

PROFILES = {"fast-timing-v1": "DELAY 1", "timing-opt-v1": "DELAY 4"}


def estimate(
    project: Path,
    output: Path,
    profile: str,
    top: str | None,
    clock: str | None,
    frequency: float | None,
    sdc: Path | None,
    top_paths: int,
    limits: Limits,
    *,
    no_clock: bool,
) -> dict:
    start = time.monotonic()
    cfg, pdk = project_inputs(project)
    if sdc is None and (source := cfg.design_sdc or effective_timing_input(cfg, None)):
        sdc = Path(_resolve_path(cfg.project_dir, source))
    if no_clock:
        effective_clock = None
    else:
        effective_clock = (clock or "").strip() or cfg.design_clock_port.strip() or None
    effective_frequency = frequency if frequency is not None else (cfg.design_frequency_mhz or None)
    plan = constraints(sdc, effective_clock, effective_frequency, no_clock=no_clock)
    with tempfile.TemporaryDirectory(prefix="ecc-timing-") as scratch:
        area, workspace, step = map_design(
            cfg,
            pdk,
            Path(scratch),
            top,
            plan.port or "",
            plan.frequency,
            limits,
            assumed=plan.assumed,
            start=start,
            profile_id=profile,
            strategy=PROFILES[profile],
            timing=True,
        )
        resolved = plan.resolve(area["clocks"])
        summary = resolved.summary()
        warnings = list(area["warnings"])
        if resolved.source == "user_sdc" and resolved.assumed:
            warnings.append("No literal primary clock period found in user SDC. Fmax unavailable.")
        status = area["status"]
        sta = None
        paths = []
        if status == "partial":
            status = "failed"
        elif status == "complete":
            if not resolved.content:
                status = "no_constrained_paths"
                warnings.append("No primary clock inferred. Specify --clock, --no-clock or --sdc.")
            elif code := worker.run(workspace, step, resolved.content, top_paths):
                status = "resource_limit" if code in (-9, 137) else "sta_failed"
                warnings.append(f"Post-synthesis STA exited with code {code}")
            else:
                status, sta, paths = read_results(
                    require_path(step.feature.dir, "STA features"),
                    require_path(step.report.dir, "STA reports"),
                    summary,
                    top_paths,
                    {m["master"] for m in area["macroInventory"]},
                )
    result = {
        "schemaVersion": "ecc-timing-measurement-v1",
        "profileId": profile,
        "synthesisStrategy": PROFILES[profile],
        "inputDigest": area["inputDigest"],
        "status": status,
        "topModule": area["topModule"],
        "sdcSource": resolved.source,
        "sdcSummary": summary,
        "postSynthSta": sta,
        "criticalPaths": paths,
        "areaMeasurement": area,
        "warnings": warnings,
        "provenance": {**area["provenance"], "sdcDigest": summary["sdcDigest"]},
        "resourceUsage": resource_usage(start),
    }
    publish(output, "timing_measurement", result, area["inferredMemories"])
    return result
