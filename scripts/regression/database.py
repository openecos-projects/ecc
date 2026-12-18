"""Compare two local ICS55 RTL-to-GDS runs. See docs/database-parity.md."""

import argparse
import gzip
import hashlib
import json
import math
import subprocess
import zlib
from pathlib import Path

PHYSICAL = {
    "flow_complete",
    "drc_clean",
    "lvs_clean",
    "sta_setup_clean",
    "sta_hold_clean",
    "lec_proven",
    "final_gds_available",
    "final_netlist_available",
}
ZERO = {
    "routing": ["route_dr_total_violation_count"],
    "drc": ["drc_count"],
    "lvs": ["lvs_count", "lvs_routing_open_count", "lvs_routing_short_count"],
    "rcx": [
        "rcx_coverage_missing_count",
        "rcx_coverage_unparseable_count",
        "rcx_spef_parse_failure_count",
    ],
    "antenna_check": [
        "antenna_violation_count",
        "antenna_check_conductors_out_of_range",
        "antenna_check_partial_areas_dropped",
        "antenna_check_pins_missing_antenna_info",
        "antenna_check_skipped_segments",
    ],
    "sta": [
        "sta_coverage_missing_count",
        "sta_coverage_unparseable_count",
        "sta_max_fanout_violation_count",
        "sta_max_capacitance_violation_count",
        "sta_max_transition_violation_count",
        "sta_setup_violation_count",
        "sta_hold_violation_count",
    ],
    "emir": [
        "emir_em_violation_count",
        "emir_em_invalid_input",
        "emir_em_no_rule",
        "emir_pg_unmapped_ground_current_a",
        "emir_pg_unmapped_power_current_a",
        "emir_pg_supplies_without_both_contacts",
    ],
}


def read(path: Path):
    return json.loads(path.read_text())


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inputs(work: Path) -> str:
    project = work.parent
    design = read(project / "project.json")["base_design"]
    rtl = project / "rtl"
    sources = [p for p in rtl.rglob("*") if p.is_file()]
    if not sources or design["rtl_list"] != ["rtl/filelist.f"]:
        raise ValueError("expected a local rtl/filelist.f project")
    entries = (rtl / "filelist.f").read_text().splitlines()
    if not any(line.strip() for line in entries):
        raise ValueError("empty RTL filelist")
    for line in entries:
        if line.strip() and (rtl / line.strip()).resolve() not in sources:
            raise ValueError("unsupported filelist entry")
    files = [
        *sources,
        project / design["sdc"],
        work / "home/params.toml",
        work / "home/cli-param-overrides.json",
    ]
    hashes = {str(p.resolve().relative_to(project)): digest(p) for p in files}
    return hashlib.sha256(json.dumps([design, hashes], sort_keys=True).encode()).hexdigest()


def signoff(cli: Path, work: Path, profile: str) -> tuple[str, dict[str, bool]]:
    result = subprocess.run(
        [
            str(cli),
            "signoff",
            "check",
            "--profile",
            profile,
            "--project",
            str(work.parent),
            "--workspace",
            str(work),
            "--json",
        ],
        capture_output=True,
        timeout=120,
    )
    header, *rows = json.loads(result.stdout)
    if (
        header["profile"] != profile
        or Path(header["workspace"]).resolve() != work
        or result.returncode != {"pass": 0, "fail": 6, "unknown": 7}[header["status"]]
    ):
        raise ValueError("inconsistent signoff result")
    required = {g["gate"] for g in rows if g["required"]}
    expected = (
        PHYSICAL
        if profile == "physical_signoff"
        else {"flow_complete", "checklist_ready", "qor_available"}
    )
    if not expected <= required:
        raise ValueError("incomplete signoff profile")
    if header["status"] == "pass" and any(
        g["required"] and (g["status"] != "pass" or g["stale"] or g["provisional"]) for g in rows
    ):
        raise ValueError("unverified required gate")
    return header["status"], {
        profile + "." + g["gate"]: g["status"] == "pass" and not g["stale"] and not g["provisional"]
        for g in rows
        if g["required"]
    }


def artifact_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("expected an absolute workspace artifact path")
    return path.resolve()


def lec(work: Path, steps: dict) -> str:
    folder = work / steps["post_route_lec"]["directory"] / "output"
    (path,) = folder.glob("*_result.json")
    result = read(path)
    for kind, stage in (("golden", "synthesis"), ("gate", "filler")):
        netlist = artifact_path(result[kind + "_verilog"])
        if (
            netlist.parent != work / steps[stage]["directory"] / "output"
            or digest(netlist) != result[kind + "_sha256"]
        ):
            return "stale"
    return result["status"]


def physical_outputs(work: Path, steps: dict, metrics: dict, *, native: bool) -> dict[str, bool]:
    """Cross-check the profile against files written by the workers."""
    gates = {"backend": False, "gds_digest": False, "spef_outputs": False, "antenna_model": False}
    for name, row in steps.items():
        if row["state"] != "Success" or name == "synthesis":
            continue
        directory = work / row["directory"]
        output = directory / "output"
        snapshot = output / "design.edb"
        geometry = (output / "geometry").is_dir()
        if native:
            with snapshot.open("rb") as stream:
                if geometry or stream.read(5) != b"ECCDB":
                    raise ValueError(f"unexpected backend in {name}")
        elif snapshot.exists() or (name != "preplace" and not geometry):
            raise ValueError(f"expected iDB in {name}")
        if name == "pre_floorplan":
            gates["backend"] = True
        elif name == "harden":
            (layout,) = output.glob("*.gds")
            merge = read(layout.with_suffix(".merge.json"))
            gates["gds_digest"] = (
                layout.stat().st_size > 0
                and merge["status"] == "complete"
                and merge["missing_count"] == 0
                and digest(layout) == merge["gds_sha256"]
            )
        elif name == "rcx":
            files = [
                artifact_path(f) for f in read(directory / "rsp.json")["outputs"]["parasitics"]
            ]
            corners = {p.name.removesuffix(".gz") for p in files}
            if len(files) != 9 or len(corners) != 9:
                continue
            for path in files:
                if path.parent != output or not path.name.endswith((".spef", ".spef.gz")):
                    raise ValueError("unexpected SPEF output")
                with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as stream:
                    if not stream.read(1):
                        raise ValueError("empty SPEF output")
                    # Reach the trailer so gzip validates both size and checksum.
                    if path.suffix == ".gz":
                        while stream.read(1024 * 1024):
                            pass
            gates["spef_outputs"] = True
        elif name == "antenna_check":
            block = read(directory / "feature/antenna_check.step.json")["antenna_check"]
            counts = [f"unmodeled_max_{kind}_car_count" for kind in ("area", "side_area", "cut")]
            for key in counts:
                if type(block.get(key)) is int and block[key] >= 0:
                    metrics[key] = block[key]
            gates["antenna_model"] = all(metrics.get(key) == 0 for key in counts)
    return gates


def full_pg_coverage(directory: Path, percent: float | None) -> bool:
    if percent == 100:
        return True
    if percent not in (100 - math.ulp(100.0), 100 + math.ulp(100.0)):
        return False
    # Reproduce the producer's multiply-before-divide rounding only for equal watts.
    try:
        supply = read(directory / "feature/emir.step.json")["emir"]["supply_coverage"]
        total = supply["total_explicit_supply_power_w"]
        analyzed = supply["power_side_analyzed_w"]
        incomplete = supply["incomplete_supply_power_w"]
        return (
            all(type(x) in (float, int) and math.isfinite(x) for x in (total, analyzed, incomplete))
            and total == analyzed > 0
            and incomplete == 0
            and supply["coverage_percent"] == percent == 100.0 * analyzed / total
        )
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def measure(work: Path, cli: Path, *, native: bool) -> dict:
    rows = read(work / "home/flow.json")["steps"]
    steps = {s["name"]: s for s in rows}
    required = {*ZERO, "synthesis", "pre_floorplan", "post_route_lec", "harden"}
    if len(rows) != len(steps) or not required <= steps.keys():
        raise ValueError("expected all required rtl2gds steps exactly once")
    if any(s["state"] == "Ongoing" for s in rows):
        raise ValueError("flow still running")
    if any(
        not isinstance(s.get("directory"), str) or (work / s["directory"]).resolve().parent != work
        for s in rows
    ):
        raise ValueError("invalid step path")
    gates = {"step." + name: step["state"] == "Success" for name, step in steps.items()}
    metrics = {}
    gates.update(physical_outputs(work, steps, metrics, native=native))
    prefixes = {"rcx": "rcx_", "sta": "sta_", "emir": "emir_", "antenna_check": "antenna_"}
    for stage in [*ZERO, "synthesis"]:
        step = steps[stage]
        if step["state"] != "Success":
            continue
        data = read(work / step["directory"] / "analysis/qor_metrics.json")["metrics"]
        for item in data:
            key, value = item["id"], item["value"]
            if (
                (
                    key in ZERO.get(stage, [])
                    or (stage in prefixes and key.startswith(prefixes[stage]))
                    or (stage == "synthesis" and key == "synthesis_cell_count")
                    or (
                        stage == "routing"
                        and key
                        in {
                            "route_dr_total_wirelength",
                            "instance_area",
                            "instance_count",
                            "net_count",
                        }
                    )
                )
                and type(value) in (float, int)
                and math.isfinite(value)
            ):
                if key in metrics:
                    raise ValueError(f"duplicate metric {key}")
                metrics[key] = value
    for keys in ZERO.values():
        for key in keys:
            gates[key] = metrics.get(key) == 0
    for key in (
        "sta_corner_count",
        "sta_expected_corner_count",
        "sta_coverage_available_count",
        "sta_coverage_expected_count",
    ):
        gates[key] = metrics.get(key) == 13
    for key in (
        "rcx_spef_file_count",
        "rcx_expected_corner_count",
        "rcx_coverage_available_count",
        "rcx_coverage_expected_count",
    ):
        gates[key] = metrics.get(key) == 9
    for key in ("sta_setup_tns", "sta_hold_tns"):
        gates[key] = metrics.get(key) == 0
    for key in ("sta_setup_wns", "sta_hold_wns"):
        gates[key] = metrics.get(key, -1) >= 0
    for key in (
        "synthesis_cell_count",
        "net_count",
        "instance_count",
        "antenna_signal_net_count",
        "antenna_gate_pin_count",
        "emir_em_evaluated",
    ):
        gates[key] = metrics.get(key, 0) > 0
    em = metrics.get("emir_em_coverage_percent", -1)
    gates["emir_em_coverage_percent"] = 100 - math.ulp(100.0) <= em <= 100
    gates["emir_pg_coverage_percent"] = full_pg_coverage(
        work / steps["emir"]["directory"], metrics.get("emir_pg_coverage_percent")
    )
    gates["ir_reported"] = metrics.get("emir_ir_drop_ratio", -1) >= 0
    gates["real_technology"] = metrics.get("emir_technology_is_synthetic") == 0
    gates["lec"] = gates["step.post_route_lec"] and lec(work, steps) == "proven"
    profiles = {}
    for name in ("physical_signoff", "rtl2gds"):
        profiles[name], required = signoff(cli, work, name)
        gates.update(required)
        gates[name] = profiles[name] == "pass"
    return {
        "gates": gates,
        "metrics": metrics,
        "profiles": profiles,
        "peak_mb": max(s.get("peak memory (mb)") or 0 for s in rows),
        "runtimes": {s["name"]: s.get("runtime") for s in rows},
    }


def compare(base: dict, candidate: dict) -> dict:
    a, b = base["gates"], candidate["gates"]
    if not a or a.keys() != b.keys():
        raise ValueError("different gate or flow definitions")
    lost = sorted(k for k in a if a[k] and not b[k])
    shared = sorted(k for k in a if not a[k] and not b[k])
    gained = sorted(k for k in a if not a[k] and b[k])
    before, after = base["metrics"], candidate["metrics"]
    changes = {
        k: after[k] - before[k]
        for k in sorted(before.keys() & after.keys())
        if after[k] != before[k]
    }
    worse = sorted(k for keys in ZERO.values() for k in keys if changes.get(k, 0) > 0)
    worse.extend(k for k in changes if k.startswith("unmodeled_max_") and changes[k] > 0)
    missing = sorted(before.keys() - after.keys())
    degraded = sorted(
        k
        for k in (
            "sta_setup_wns",
            "sta_hold_wns",
            "sta_setup_tns",
            "sta_hold_tns",
            "emir_pg_coverage_percent",
            "emir_em_coverage_percent",
            "sta_coverage_available_count",
            "rcx_coverage_available_count",
        )
        if changes.get(k, 0) < 0 and not b.get(k)
    )
    status = (
        "regression"
        if lost or worse or missing or degraded
        else "unresolved"
        if shared or gained
        else "sample_pass"
    )
    return {
        "status": status,
        "lost": lost,
        "increased_violations": worse,
        "changes": changes,
        "missing_metrics": missing,
        "degraded": degraded,
        "shared": shared,
        "gained": gained,
        "idb": base,
        "eccdb": candidate,
    }


def pair(left: Path, right: Path, idb: Path, eccdb: Path) -> dict:
    side = "inputs"
    try:
        left, right = left.resolve(), right.resolve()
        fingerprint = inputs(left)
        if left == right or idb.resolve() == eccdb.resolve() or fingerprint != inputs(right):
            raise ValueError("same run, same CLI or different inputs")
        side = "idb"
        base = measure(left, idb, native=False)
        side = "eccdb"
        candidate = measure(right, eccdb, native=True)
        side = "comparison"
        return {"inputs": fingerprint, **compare(base, candidate)}
    except (
        OSError,
        EOFError,
        zlib.error,
        ValueError,
        TypeError,
        KeyError,
        subprocess.TimeoutExpired,
    ) as error:
        return {
            "status": "candidate_error" if side == "eccdb" else "incomparable",
            "side": side,
            "reason": str(error),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("idb_cli", "eccdb_cli", "idb_projects", "eccdb_projects"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("cases", nargs="+")
    args = parser.parse_args()
    report = {}
    for name in args.cases:
        if not name or Path(name).name != name or name == ".." or name in report:
            parser.error("expected unique project names")
        report[name] = pair(
            args.idb_projects / name / "bench",
            args.eccdb_projects / name / "bench",
            args.idb_cli.absolute(),
            args.eccdb_cli.absolute(),
        )
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(any(case["status"] != "sample_pass" for case in report.values()))


if __name__ == "__main__":
    raise SystemExit(main())
