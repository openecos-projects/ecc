# Set up a project and PDK

Use the read-only policy while identifying inputs and checking installed tools.

## Establish the project

1. Call `ecc_capabilities` to identify the runtime and policy.
2. Call `ecc_list_projects` and select the intended project.
3. Call `ecc_project_info` and record its design top and workspace IDs.
4. Inspect the declared RTL, filelist, constraints, and PDK family.
5. Check that the project root is inside the MCP local containment root.

A local project selector can be relative to `--project`. In cloud mode, use the
project ID returned by the API.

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
