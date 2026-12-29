"""Post-harden GDS LVS runner (transistor-level or black-box) using KLayout ``ics55.lvs``."""

from pathlib import Path

from chipcompiler.data.types import SkippableStepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool.gds_labels import (
    chip_finish_origin_shift,
    stamp_def_port_labels_on_gds,
)
from chipcompiler.tools.klayout_tool.lvsdb import LvsdbReport, parse_lvsdb
from chipcompiler.tools.klayout_tool.spice_netlist import (
    generate_spice_netlist,
    load_bondpad_masters,
    load_global_connect,
)
from chipcompiler.tools.klayout_tool.step_io import (
    choice_option,
    discard,
    input_gds,
    pdk_file,
    positive_int_option,
    run_batch,
    step_files,
    step_options,
    top_cell,
    write_step_json,
)

STEP = SkippableStepEnum.GDS_LVS.value
LVS_MODES = ("transistor", "blackbox")


def _format_lvs_summary(
    *,
    top_cell: str,
    mode: str,
    blackbox_cells: int,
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
        f"GDS LVS Summary: {top_cell}",
        f"Status: {report.status} (matched={report.matched})",
        f"Mode: {mode}"
        + (f" ({blackbox_cells} library cells black-boxed)" if blackbox_cells else ""),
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
        f"  Layout subcircuits:    {report.layout_subcircuits}",
        f"  Schematic subcircuits: {report.schematic_subcircuits}",
        f"  Layout nets:       {report.layout_nets}",
        f"  Schematic nets:    {report.schematic_nets}",
        f"  Net mismatches:    {report.net_mismatches}",
        f"  Device mismatches: {report.device_mismatches}",
        f"  Pin mismatches:    {report.pin_mismatches}",
        f"  Subcircuit mismatches: {report.subcircuit_mismatches}",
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
    """Run GDS LVS and publish ``.lvsdb``, summary and step JSON.

    ``gds_lvs.mode`` is ``transistor`` (every library cell compared device by
    device) or ``blackbox`` (library cells compared by their pins only).

    Every failure raises with its reason. All outputs are removed first, so a
    failed rerun never leaves a passing result behind.
    """
    files = step_files(step)
    cell = top_cell(workspace)
    prefix = workspace.design.name or cell
    labeled_gds = files.data_dir / f"{prefix}_lvs_input.gds"
    schematic_spice = files.output_gds.parent / f"{prefix}_schematic.spice"
    lvsdb_path = files.report_dir / f"{prefix}.lvsdb"
    extracted_netlist = files.report_dir / f"{prefix}_extracted.cir"
    summary_rpt = files.report_dir / f"{STEP}_summary.rpt"
    discard(
        labeled_gds,
        schematic_spice,
        lvsdb_path,
        extracted_netlist,
        summary_rpt,
        files.feature_json,
    )

    options = step_options(workspace, STEP)
    timeout_s = positive_int_option(options, "timeout_s", default=3600)
    mode = choice_option(options, "mode", choices=LVS_MODES, default="transistor")
    gds = input_gds(step)
    if step.input.def_ is None:
        raise ValueError(f"{STEP}: step input DEF is not configured")
    input_def = Path(step.input.def_)
    if not input_def.is_file() or input_def.stat().st_size == 0:
        raise FileNotFoundError(f"{STEP}: input DEF is missing or empty: {input_def}")
    deck = pdk_file(workspace, "klayout_lvs_deck")
    cdl_files = [Path(p) for p in workspace.pdk.cdl]
    if not cdl_files:
        raise FileNotFoundError("PDK CDL netlist list (workspace.pdk.cdl) is empty for gds_lvs")
    for cdl_path in cdl_files:
        if not cdl_path.is_file():
            raise FileNotFoundError(f"PDK CDL netlist not found: {cdl_path}")

    netlist_res = generate_spice_netlist(
        def_path=input_def,
        cdl_paths=cdl_files,
        output_spice=schematic_spice,
        top_cell=cell,
        global_connect=load_global_connect(workspace),
        extra_physical_masters=load_bondpad_masters(workspace),
    )
    if netlist_res.emitted_instances == 0:
        raise ValueError(f"{STEP}: schematic netlist has no active instances: {input_def}")

    origin_shift = chip_finish_origin_shift(workspace, gds)
    stamped_labels = stamp_def_port_labels_on_gds(
        input_gds=gds,
        def_path=input_def,
        output_gds=labeled_gds,
        top_cell=cell,
        origin_shift_um=origin_shift,
    )

    rd_vars = {
        "input": str(labeled_gds),
        "topcell": cell,
        "schematic": str(schematic_spice),
        "report": str(lvsdb_path),
        "target_netlist": str(extracted_netlist),
    }
    # Black-box mode: the library cells this schematic uses are compared by
    # their pins, so LVS checks the wiring between them (abstract LVS).
    blackbox_cells = netlist_res.library_cells if mode == "blackbox" else []
    if blackbox_cells:
        rd_vars["blackbox_cells"] = ",".join(blackbox_cells)
    run_batch(deck, rd_vars, files.log, timeout_s)
    report = parse_lvsdb(lvsdb_path)

    summary_rpt.write_text(
        _format_lvs_summary(
            top_cell=cell,
            mode=mode,
            blackbox_cells=len(blackbox_cells),
            report=report,
            input_gds=gds,
            input_def=input_def,
            deck=deck,
            schematic_spice=schematic_spice,
            lvsdb_path=lvsdb_path,
            extracted_netlist=extracted_netlist,
            emitted_instances=netlist_res.emitted_instances,
            omitted_physical_instances=netlist_res.omitted_physical_instances,
            stamped_labels=len(stamped_labels),
        ),
        encoding="utf-8",
    )
    write_step_json(
        workspace,
        step,
        files,
        {
            "input_gds": str(gds),
            "input_def": str(input_def),
            "labeled_gds": files.relative(labeled_gds),
            "deck": str(deck),
            "schematic_spice": files.relative(schematic_spice),
            "extracted_netlist": files.relative(extracted_netlist),
            "report_lvsdb": files.relative(lvsdb_path),
            "report_summary": files.relative(summary_rpt),
            "mode": mode,
            "blackbox_cells": blackbox_cells,
            "matched": report.matched,
            "status": report.status,
            "layout_devices": report.layout_devices,
            "schematic_devices": report.schematic_devices,
            "layout_subcircuits": report.layout_subcircuits,
            "schematic_subcircuits": report.schematic_subcircuits,
            "layout_nets": report.layout_nets,
            "schematic_nets": report.schematic_nets,
            "mismatched_circuits": report.mismatched_circuits,
            "net_mismatches": report.net_mismatches,
            "device_mismatches": report.device_mismatches,
            "pin_mismatches": report.pin_mismatches,
            "subcircuit_mismatches": report.subcircuit_mismatches,
            "emitted_instances": netlist_res.emitted_instances,
            "omitted_physical_instances": netlist_res.omitted_physical_instances,
            "stamped_labels": len(stamped_labels),
            "origin_shift_um": list(origin_shift),
        },
    )
    return True
