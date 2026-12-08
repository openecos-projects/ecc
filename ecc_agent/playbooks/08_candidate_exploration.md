# Explore and adopt a candidate

Use candidate policy for experiments. Adoption, including a dry run, requires
workspace-write.

## Establish the comparison

1. Copy the exact source `workspaceId` from `ecc_project_info` or the task.
   Omit `projectId` locally. In cloud mode use the ID from `ecc_list_projects`.
2. Batch independent reads in one turn to conserve `maxTurns`. Request
   `ecc_workspace_status`, bounded `ecc_diagnose`, and `ecc_param_list`
   together. Record the baseline revision, target metric, and valid override keys.
3. Choose `from` at the earliest affected step and `to` at the stage whose
   metrics will decide the comparison. Use the same range for each candidate.

## Create and run

- For one candidate, call `ecc_candidate_create` with the source and `sets`.
  For a sweep, call `ecc_sweep_create` with the source, a prefix such as
  `cand_setup`, and two to six variants. Give each variant a `sets` array of
  `key=value` strings. Reuse the candidate IDs in the response.
- Pass `skipDisplayPlots=true` for faster sweeps. Set `runImmediately=true`
  for a short sweep that should run now, or `false` to create without running.
- For long cloud runs, submit each candidate via `ecc_candidate_run`. It
  returns a `jobId` immediately. Poll `ecc_job_status` with that ID across
  turns. Omit `jobId` and supply `workspaceId` to resolve its newest active
  job or, if idle, its most recently completed job. Locally,
  `ecc_job_status` takes the candidate's `workspaceId`.

## Compare, preview, then confirm

1. After runs finish, use `ecc_compare_workspaces` for a pair or
   `ecc_sweep_compare` with the source and returned `candidateIds` for a sweep.
   Check completion, WNS, area, and DRC at matching stages before selecting a winner.
2. Call `ecc_candidate_adopt` with the original source as `workspaceId`, the
   chosen `candidateId`, and `dryRun=true`. Review the exact sets and unsets.
   Limit `keys` to intended overrides. Display-only changes are excluded by default.
3. Present the comparison and patch for human confirmation. After approval,
   apply the reviewed keys with the source's `expectedRevision` when available,
   then rerun the affected baseline steps to verify the result.
