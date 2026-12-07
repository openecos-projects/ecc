# Diagnose placement and congestion

Use the placement reports and saved geometry to locate the limiting regions.

## Read the baseline

1. Call `ecc_workspace_status` for the baseline.
2. Probe saved geometry with `ecc_geometry_probe` and `query="summary"` first.
   Use the exact workspace ID. Read placement, legalization, and routing
   reports for the stage represented by the snapshot.
3. Check cell density, overflow, utilization, and legality.
4. Inspect routing layer demand and capacity around the largest hotspots.
5. Record timing and wirelength evidence from comparable stages.

## Identify likely causes

- Check macro channels and pin access before changing global density.
- Review blockages and padding around high-demand regions.
- Check that layer restrictions match the intended routing strategy.
- Review whether density hotspots persist after legalization.
- Use the summary's layer IDs and a hotspot coordinate for a focused point query.

## Test a focused change

- Look up supported parameter names and ranges with `ecc_param_list`.
- Fork from the earliest affected step and set one placement or congestion knob.
- Set `skipDisplayPlots=true` when creating exploratory candidates or sweeps.
  Use `ecc_candidate_run` to execute the relevant range.
- Inspect congestion, timing, and legality in the candidate.
- Compare equivalent stages with `ecc_compare_workspaces`.

## Decide whether to keep it

Prefer a candidate with usable downstream evidence. Record the congestion
delta, the affected layers, and any timing or area trade-offs. Refresh
thumbnails only when the visual review requires them.
