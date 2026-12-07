# Review floorplan and macro placement

Read floorplan and macro placement evidence before modifying coordinates.

## Inspect the current floorplan

1. Read the floorplan and macro placement reports using `ecc_read_report`.
2. Call `ecc_macro_manage` with `action="show"` for the exact workspace ID.
   This inspection works under read-only policy.
3. Check die and core dimensions, utilization, and site alignment.
4. Review macro halos, blockages, IO access, and routing channels.
5. For saved layout, call `ecc_geometry_probe` with `query="summary"` first.
   Supply the workspace ID, or a project-relative `manifestPath` for a local
   manifest. Use the reported layers and instance names for focused queries.

Keep the coordinate units and allowed orientations with each placement record.

## Apply a placement in a candidate

- Fork the workspace from the first step affected by the macro placement.
- Review the candidate's current placement records before editing.
- Use `ecc_macro_manage` with `set` to change one instance or `remove` to clear it.
- Use `import` to replace a placement set from a reviewed Tcl handoff.
- Pass project-relative `path` or Tcl `content` locally. Cloud import takes `content`.
- Macro changes require the workspace-write policy.

## Review the resulting layout

- Rerun affected floorplan and placement steps.
- Verify orientations and site-aligned locations in committed outputs.
- Inspect congestion near macro pins and narrow channels.
- Check that clocks and power routing retain viable paths.
- Compare utilization, congestion, and timing against the same baseline stage.

Keep the revision, placement list, and corresponding floorplan evidence
together when transferring the result.
