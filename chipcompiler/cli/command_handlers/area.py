"""Resolve project inputs read-only and publish the area measurement contract."""

import hashlib
import json
import re
import resource
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, replace
from pathlib import Path

from chipcompiler.cli.core.inputs import PdkShowInput, output_options, project_options
from chipcompiler.cli.core.invocation import build_context
from chipcompiler.cli.core.types import CommandResult
from chipcompiler.cli.core.version_info import build_identity, ecc_version
from chipcompiler.cli.project.config import (
    ProjectConfig,
    infer_pdk_name,
    resolve_pdk_root,
    resolve_rtl,
)
from chipcompiler.cli.project.effective_config import resolve_effective_config
from chipcompiler.cli.project.params import project_parameter_pdk
from chipcompiler.data.parameter import Parameters
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import OriginDesign, Workspace
from chipcompiler.data.workspace.sdc import no_clock_budget
from chipcompiler.tools.lec_result import input_digest
from chipcompiler.tools.yosys.area.library import read_library
from chipcompiler.tools.yosys.area.measure import measure
from chipcompiler.tools.yosys.area.memory import Limits
from chipcompiler.tools.yosys.area.runner import PROFILE, SCRIPTS, STRATEGY, synthesize
from chipcompiler.utility.file import write_text_atomic
from chipcompiler.utility.filelist import FILELIST_SUFFIXES, format_filelist_path


def project_inputs(project: Path | None, pdk_name: str | None = None) -> tuple[ProjectConfig, PDK]:
    ctx = build_context(
        PdkShowInput(output_options(), project_options(str(project) if project else None))
    )
    if ctx.config_error:
        raise ValueError(ctx.config_error)
    cfg = ctx.config
    if ctx.project_state == "manifest":
        effective = resolve_effective_config(ctx, None, cfg)
        if isinstance(effective, CommandResult):
            raise ValueError(str(effective.records))
        cfg = effective[0]
    if cfg is None:
        cfg = ProjectConfig(project_dir=ctx.project_dir)
    if cfg._toml_error:
        raise ValueError(cfg._toml_error)
    name = pdk_name or cfg.pdk_name or infer_pdk_name(resolve_pdk_root(cfg))
    pdk = project_parameter_pdk(replace(cfg, pdk_name=name))
    assert pdk is not None
    pdk.validate(cfg.pdk_overrides, check_gds=False)
    return cfg, pdk


def _rtl(cfg: ProjectConfig, work: Path) -> tuple[Path | None, Path | None]:
    root = Path(cfg.project_dir)
    if not cfg.design_rtl:
        directory = next((root / d for d in ("rtl", "src") if (root / d).is_dir()), root)
        files = sorted(p for p in directory.iterdir() if p.is_file())
        sources = [p for p in files if p.suffix in FILELIST_SUFFIXES] or [
            p for p in files if p.suffix in {".v", ".sv"}
        ]
        if not sources:
            raise ValueError(f"No RTL found in {directory}")
        cfg = replace(cfg, design_rtl=[str(p) for p in sources])
    if len(cfg.design_rtl) > 1:
        entries = [format_filelist_path(str(root / path)) for path in cfg.design_rtl]
        listing = work / "sources.f"
        listing.write_text("\n".join(entries) + "\n")
        return None, listing
    _, rtl, filelist = resolve_rtl(cfg)
    return Path(rtl) if rtl else None, Path(filelist) if filelist else None


def _commit() -> str | None:
    commit, _ = build_identity()
    if commit or not shutil.which("git"):
        return commit
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() or None


def estimate(
    project: Path,
    output: Path,
    top: str | None,
    clock: str | None,
    frequency: float | None,
    limits: Limits,
    *,
    no_clock: bool,
) -> dict:
    start = time.monotonic()
    cfg, pdk = project_inputs(project)
    frequency, source = no_clock_budget(
        frequency if frequency is not None else cfg.design_frequency_mhz
    )
    clock = "" if no_clock else clock or cfg.design_clock_port
    with tempfile.TemporaryDirectory(prefix="ecc-area-") as scratch:
        measurement, _, _ = map_design(
            cfg,
            pdk,
            Path(scratch),
            top,
            clock,
            frequency,
            limits,
            assumed=source == "default",
            start=start,
        )
    publish(output, "measurement", measurement, measurement["inferredMemories"])
    return measurement


def map_design(
    cfg: ProjectConfig,
    pdk: PDK,
    work: Path,
    top: str | None,
    clock: str,
    frequency: float,
    limits: Limits,
    *,
    assumed: bool,
    start: float,
    profile_id: str = PROFILE,
    strategy: str = STRATEGY,
    timing: bool = False,
) -> tuple[dict, Workspace, YosysStep]:
    """Measure one mapping, keeping its scratch step available for optional STA."""
    library = read_library(pdk)
    synthesis = {
        "strategy": strategy,
        "slang_args": cfg.params_overrides.get("synthesis.slang_args", []),
    }
    rtl, listing = _rtl(cfg, work)
    digest = input_digest(listing or rtl, kind="rtl_filelist" if listing else "rtl")
    if digest is None:
        raise ValueError(f"Cannot resolve synthesis inputs for {listing or rtl}")
    design = OriginDesign(
        name="estimate",
        top_module=top or cfg.design_top,
        origin_verilog=rtl,
        input_filelist=listing,
    )
    params = Parameters(data={"frequency_max": frequency, "synthesis": synthesis})
    workspace = Workspace(directory=work, design=design, pdk=pdk, parameters=params)
    mapping, step = synthesize(workspace, library, limits, timing=timing)
    design.top_module = mapping.top
    result = measure(mapping, library, clock, frequency, assumed=assumed)
    profile = hashlib.sha256(
        json.dumps([profile_id, synthesis, asdict(limits), frequency], sort_keys=True).encode()
    )
    for script in ("yosys_synthesis.tcl", "init_tech.tcl"):
        profile.update((SCRIPTS / script).read_bytes())
    version = pdk.version
    if pdk.root and re.fullmatch(r"\d+\.\d+\.\d+", pdk.root.name):
        version = "v" + pdk.root.name
    provenance = {
        "eccVersion": ecc_version(),
        "eccCommit": _commit(),
        "yosysVersion": mapping.version,
        "pdkId": pdk.name,
        "pdkVersion": version,
        **library.digests(),
        "synthesisProfileDigest": profile.hexdigest(),
    }
    measurement = {
        "schemaVersion": "ecc-area-measurement-v1",
        "profileId": profile_id,
        "synthesisStrategy": strategy,
        "inputDigest": digest[0],
        **result,
        "provenance": provenance,
        "resourceUsage": resource_usage(start),
    }
    return measurement, workspace, step


def resource_usage(start: float) -> dict:
    peak = max(
        resource.getrusage(who).ru_maxrss
        for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
    )
    return {"wallMs": round((time.monotonic() - start) * 1000), "peakRssMb": round(peak / 1024, 2)}


def publish(output: Path, filename: str, measurement: dict, memories: list[dict]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for name, data in (
        ("memory_inventory", memories),
        ("provenance", measurement["provenance"]),
        ("resource_usage", measurement["resourceUsage"]),
        (filename, measurement),
    ):
        write_text_atomic(
            output / (name + ".json"), json.dumps(data, indent=2, allow_nan=False) + "\n"
        )
