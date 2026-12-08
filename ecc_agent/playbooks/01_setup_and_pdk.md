# Set up a project and PDK

Use the read-only policy while identifying inputs and checking installed tools.

## Establish the project

1. In local stdio mode, omit `projectId` (or pass `"."`) for the active project.
   Call `ecc_project_info` with `{}`. In cloud mode, call `ecc_list_projects`
   first, then pass the selected project ID to `ecc_project_info`.
2. Copy the exact workspace ID from the project record. Use `baseline` only
   when it is the declared ID. Never guess placeholder project or workspace IDs.
3. Batch independent reads in one turn to conserve `maxTurns`. For example,
   request `ecc_capabilities` alongside the first project lookup.
4. Inspect the design top, RTL, filelist, constraints, and PDK family.
   Run `ecc_fastcheck` for sub-second slang/verilator syntax and lint checks, using `overrides` for unsaved RTL.
   Preview edits with `ecc_file_patch(dryRun=true)` and apply with the returned `baseSha256`.

For raw RTL, call `ecc_project_configure(action='discover')`, check the suggested
top and sources with `ecc_fastcheck`, then use workspace-write policy and
`ecc_project_configure(action='configure')` to prepare the baseline.

## Check the process kit

- Verify the selected library family, release, and available timing corners.
- Confirm LEF, Liberty, and technology inputs refer to the same PDK release.
- Keep process-specific layer names and units in parameter records.
- In a terminal, use `ecc pdk` and `ecc check` to diagnose local setup.
- Use `ecc_fe_check` when advertised to validate the frontend inputs.

## Confirm readiness

- Read status for the chosen workspace and identify its first pending step.
- Use `ecc_param_list` with `all=true` to inspect effective defaults and overrides.
- Investigate missing inputs before attempting a candidate run.
- Record the project ID, workspace ID, design top, PDK release, and timing target.

A workspace status of success describes committed step results. Confirm that
the project inputs and the workspace being inspected are the intended ones.
