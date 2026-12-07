# Explore and adopt a candidate

Use the candidate policy for experiments and workspace-write for adoption.

## Record the baseline

1. Read `ecc_workspace_status` and `ecc_diagnose` for the source workspace.
2. Use `ecc_param_list` to check that each proposed override is valid.
3. Select the earliest affected step and the last step needed for comparison.
4. Record the baseline revision and metrics that determine success.

## Create and run the experiment

- Call `ecc_candidate_create` with the source workspace and proposed `sets`.
- Supply `from` and `to` if a bounded range is sufficient.
- By default the candidate suppresses display plots to reduce run time.
- Call `ecc_candidate_run` on the returned candidate ID.
- In cloud mode, poll `ecc_job_status` with the job ID and request a log tail as needed.
- In local mode, read status using the candidate workspace ID.

## Compare and adopt

- Read the candidate's committed reports and compare workspaces.
- Check timing, physical violations, area, and completeness of the chosen range.
- Review the proposal with `ecc_candidate_adopt` and `dryRun=true`.
- Select only the reviewed parameter keys and pin `expectedRevision` when available.
- Apply the accepted patch and rerun the source workspace from its affected step.

Keep the candidate ID, parameter patch, and comparison evidence with the
decision. Display-only overrides are excluded from adoption unless requested
through `includeDisplayParams`.
