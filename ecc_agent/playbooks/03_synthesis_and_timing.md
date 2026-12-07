# Diagnose synthesis and timing

Use committed reports to establish the starting point before changing constraints.

## Inspect the flow

1. Read `ecc_workspace_status` and identify synthesis and STA step IDs.
2. Call `ecc_diagnose` for the workspace.
3. Read the synthesis step report and its log if synthesis failed.
4. Read the applicable STA report and identify the failing corners and checks.
5. Inspect `ecc_param_list` for the effective frequency and STA settings.

## Understand the timing evidence

- Check that clocks exist and cover the expected registers.
- Verify units and intended input and output delays.
- Review unconstrained endpoints and exceptions against the design intent.
- Record worst slack, total negative slack, and violating path counts per corner.
- Read representative path startpoints, endpoints, and delay components.
- Compare results at the same flow stage and timing corner.

## Evaluate a change

- Create a candidate and select the first step affected by the proposed edit.
- Change one constraint or synthesis control at a time when practical.
- Run the candidate and read the new synthesis, equivalence, and timing reports.
- Use `ecc_compare_workspaces` to check timing along with area and power.
- Use `ecc_candidate_adopt` with `dryRun=true` to review the exact parameter patch.

Record the revision and corner for every slack value you compare. If a run
failed early, compare the evidence available at its last committed step.
