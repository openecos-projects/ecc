# Diagnose synthesis and timing

Use committed reports to establish the starting point before changing constraints.

## Inspect the flow

1. Pass the exact `workspaceId` from `ecc_project_info` (for example, `baseline`).
   If the task supplies the exact ID, reuse it. Omit `projectId` in local stdio mode.
2. Batch `ecc_workspace_status` with `ecc_diagnose` in one turn. Start with
   `maxFindings=5` and `maxCriticalPaths=3`. Use the returned synthesis and STA step IDs.
3. Read the synthesis step report and its log if synthesis failed.
4. Read the applicable STA report and identify the failing corners and checks.
5. Inspect `ecc_param_list` for the effective frequency and STA settings.

## Understand the timing evidence

- Check that clocks exist and cover the expected registers.
- Verify units and intended input and output delays.
- Review unconstrained endpoints and exceptions against the design intent.
- Record worst slack, total negative slack, and violating path counts per corner.
- Read `staAttribution` alongside the path endpoints. Use `logicLevels`,
  `cellDelayNs`, `netDelayNs`, and `bottleneckCategory` to choose RTL or
  synthesis changes for deep logic, or placement density and floorplan tuning for net delay.
- Compare results at the same flow stage and timing corner.

## Evaluate a change

- Create a candidate and select the first step affected by the proposed edit.
- Change one constraint or synthesis control at a time when practical.
- Run the candidate and read the new synthesis, equivalence, and timing reports.
- Compare one candidate with `ecc_compare_workspaces`, or a sweep with
  `ecc_sweep_compare` using the baseline ID and the returned candidate IDs.
  Check WNS, TNS, area, and DRC at the same stage.
- Select a candidate from the measured deltas, then call `ecc_candidate_adopt`
  with `dryRun=true`. Present the patch for human confirmation before applying it.

Record the revision and corner for every slack value you compare. If a run
failed early, compare the evidence available at its last committed step.
