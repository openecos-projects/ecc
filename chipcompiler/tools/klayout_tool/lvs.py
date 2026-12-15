"""Post-harden transistor-level GDS LVS runner using KLayout ``ics55.lvs``."""

import json
from pathlib import Path

from chipcompiler.data import EccStep, SkippableStepEnum, ToolName, Workspace
from chipcompiler.data.step import StepDirectories
from chipcompiler.tools.klayout_tool.cli import run_klayout_batch
from chipcompiler.tools.klayout_tool.gds_labels import (
    read_chip_finish_origin_shift,
    stamp_def_port_labels_on_gds,
)
from chipcompiler.tools.klayout_tool.lvsdb import LvsdbReport, parse_lvsdb
from chipcompiler.tools.klayout_tool.spice_netlist import (
    generate_spice_netlist,
    load_global_connect,
)


def _step_relative(step_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(step_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def _format_lvs_summary(
    *,
    design_name: str,
    report: LvsdbReport,
    input_gds: Path,
    input_def: Path,
    deck: Path,
    schematic_spice: Path,
    lvsdb_path: Path,
    extracted_netlist: Path,
    emitted_instances: int,
    omitted_physical_instances: int,
    stamped_labels: int,
) -> str:
    lines = [
        f"GDS LVS Summary: {design_name}",
        f"Status: {report.status} (matched={report.matched})",
        f"Input GDS: {input_gds}",
        f"Input DEF: {input_def}",
        f"LVS Deck: {deck}",
        f"Schematic SPICE: {schematic_spice}",
        f"Extracted Netlist: {extracted_netlist}",
        f"LVS Database: {lvsdb_path}",
        "",
        "Counts:",
        f"  Layout devices:    {report.layout_devices}",
        f"  Schematic devices: {report.schematic_devices}",
        f"  Layout nets:       {report.layout_nets}",
        f"  Schematic nets:    {report.schematic_nets}",
        f"  Net mismatches:    {report.net_mismatches}",
        f"  Device mismatches: {report.device_mismatches}",
        f"  Pin mismatches:    {report.pin_mismatches}",
        f"  SPICE instances:   {emitted_instances} "
        f"(omitted physical: {omitted_physical_instances})",
        f"  Stamped labels:    {stamped_labels}",
    ]
    if report.mismatched_circuits:
        lines.append("")
        lines.append("Mismatched circuits:")
        lines.extend(f"  - {name}" for name in report.mismatched_circuits)
    if report.log_messages:
        lines.append("")
        lines.append("KLayout LVS log messages:")
        lines.extend(f"  {msg}" for msg in report.log_messages[:20])
    lines.append("")
    return "\n".join(lines)


def run_gds_lvs(workspace: Workspace, step: EccStep) -> bool:
    """Execute post-harden transistor-level GDS LVS and emit ``.lvsdb`` + step summary."""
    design_name = getattr(getattr(workspace, "design", None), "name", "") or ""
    if not design_name:
        raise ValueError("Workspace design name is required for gds_lvs")

    input_gds = step.input.gds
    if input_gds is None or not Path(input_gds).is_file() or Path(input_gds).stat().st_size == 0:
        raise FileNotFoundError(f"gds_lvs requires a non-empty input GDS: {input_gds}")

    input_def = step.input.def_
    if input_def is None or not Path(input_def).is_file() or Path(input_def).stat().st_size == 0:
        raise FileNotFoundError(f"gds_lvs requires a non-empty input DEF: {input_def}")

    pdk = workspace.pdk
    if pdk is None:
        raise FileNotFoundError("gds_lvs requires a configured workspace PDK")

    lvs_deck = pdk.klayout_lvs_deck
    if lvs_deck is None or not Path(lvs_deck).is_file():
        raise FileNotFoundError(f"PDK KLayout LVS deck not found: {lvs_deck}")

    cdl_files = [Path(p) for p in (pdk.cdl or [])]
    if not cdl_files:
        raise FileNotFoundError("PDK CDL netlist list (workspace.pdk.cdl) is empty for gds_lvs")
    for cdl_path in cdl_files:
        if not cdl_path.is_file():
            raise FileNotFoundError(f"PDK CDL netlist not found: {cdl_path}")

    step_dir = (
        Path(step.directory)
        if step.directory is not None
        else StepDirectories.of(workspace).path(step.name or SkippableStepEnum.GDS_LVS.value)
    )
    output_dir = Path(step.output.dir) if step.output.dir is not None else step_dir / "output"
    data_dir = Path(step.data.dir) if step.data.dir is not None else step_dir / "data"
    report_dir = Path(step.report.dir) if step.report.dir is not None else step_dir / "report"
    feature_dir = Path(step.feature.dir) if step.feature.dir is not None else step_dir / "feature"
    log_dir = Path(step.log.dir) if step.log.dir is not None else step_dir / "log"
    for directory in (output_dir, data_dir, report_dir, feature_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)

    schematic_spice = output_dir / f"{design_name}_schematic.spice"
    labeled_gds = data_dir / f"{design_name}_lvs_input.gds"
    lvsdb_path = report_dir / f"{design_name}.lvsdb"
    extracted_netlist = report_dir / f"{design_name}_extracted.cir"
    summary_rpt = report_dir / "gds_lvs_summary.rpt"
    step_json_path = (
        Path(step.feature.step)
        if step.feature.step is not None
        else feature_dir / f"{SkippableStepEnum.GDS_LVS.value}.step.json"
    )
    log_path = Path(step.log.file) if step.log.file is not None else log_dir / "gds_lvs.log"

    global_connect = load_global_connect(workspace)
    netlist_res = generate_spice_netlist(
        def_path=input_def,
        cdl_paths=cdl_files,
        output_spice=schematic_spice,
        top_cell=design_name,
        global_connect=global_connect,
    )

    origin_shift = read_chip_finish_origin_shift(workspace)
    stamped_labels = stamp_def_port_labels_on_gds(
        input_gds=input_gds,
        def_path=input_def,
        output_gds=labeled_gds,
        top_cell=design_name,
        origin_shift_um=origin_shift,
    )

    completed = run_klayout_batch(
        script=Path(lvs_deck),
        rd_vars={
            "input": str(labeled_gds),
            "topcell": design_name,
            "schematic": str(schematic_spice),
            "report": str(lvsdb_path),
            "target_netlist": str(extracted_netlist),
        },
        log_path=log_path,
    )
    if completed.returncode != 0:
        return False

    try:
        report = parse_lvsdb(lvsdb_path)
    except ValueError:
        return False

    summary_rpt.write_text(
        _format_lvs_summary(
            design_name=design_name,
            report=report,
            input_gds=Path(input_gds),
            input_def=Path(input_def),
            deck=Path(lvs_deck),
            schematic_spice=schematic_spice,
            lvsdb_path=lvsdb_path,
            extracted_netlist=extracted_netlist,
            emitted_instances=netlist_res.emitted_instances,
            omitted_physical_instances=netlist_res.omitted_physical_instances,
            stamped_labels=len(stamped_labels),
        ),
        encoding="utf-8",
    )

    payload = {
        "schema_version": 1,
        "step": SkippableStepEnum.GDS_LVS.value,
        "tool": ToolName.KLAYOUT.value,
        "input_gds": str(input_gds),
        "input_def": str(input_def),
        "labeled_gds": _step_relative(step_dir, labeled_gds),
        "deck": str(lvs_deck),
        "schematic_spice": _step_relative(step_dir, schematic_spice),
        "extracted_netlist": _step_relative(step_dir, extracted_netlist),
        "report_lvsdb": _step_relative(step_dir, lvsdb_path),
        "matched": report.matched,
        "status": report.status,
        "layout_devices": report.layout_devices,
        "schematic_devices": report.schematic_devices,
        "layout_nets": report.layout_nets,
        "schematic_nets": report.schematic_nets,
        "mismatched_circuits": report.mismatched_circuits,
        "net_mismatches": report.net_mismatches,
        "device_mismatches": report.device_mismatches,
        "pin_mismatches": report.pin_mismatches,
        "emitted_instances": netlist_res.emitted_instances,
        "omitted_physical_instances": netlist_res.omitted_physical_instances,
        "stamped_labels": len(stamped_labels),
        "origin_shift_um": [origin_shift[0], origin_shift[1]],
    }
    step_json_path.parent.mkdir(parents=True, exist_ok=True)
    step_json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return True
