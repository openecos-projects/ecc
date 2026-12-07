# Review floorplan and macro placement

Read floorplan and macro placement evidence before modifying coordinates.

## Inspect the current floorplan

1. Read the floorplan and macro placement reports using `ecc_read_report`.
2. Call `ecc_macro_manage` with `action=show` for the chosen workspace.
3. Check die and core dimensions, utilization, and site alignment.
4. Review macro halos, blockages, IO access, and routing channels.
5. Use `ecc_geom_probe` on the relevant manifest when the tool is available.

Keep the coordinate units and allowed orientations with each placement record.

## Apply a placement in a candidate

- Fork the workspace from the first step affected by the macro placement.
- Review the candidate's current placement records before editing.
- Use `ecc_macro_manage` with `set` to change one instance or `remove` to clear it.
- Use `import` to replace a placement set from a reviewed Tcl handoff.
- In local mode, keep the source file under the project boundary.
- Macro changes require the workspace-write policy.

## Review the resulting layout

- Rerun affected floorplan and placement steps.
- Verify orientations and site-aligned locations in committed outputs.
- Inspect congestion near macro pins and narrow channels.
- Check that clocks and power routing retain viable paths.
- Compare utilization, congestion, and timing against the same baseline stage.

Keep the revision, placement list, and corresponding floorplan evidence
together when transferring the result.
