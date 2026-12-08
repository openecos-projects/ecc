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

## L2 asynchronous auto-tuning

Call `ecc_tune_session` with `action=start` and the source `workspaceId`.
Project `specTargets` supply the goals. Pass `targets` for session-specific
overrides. Each round forks isolated `cand_l2_*` workspaces, varies catalogued
physical parameters, and skips display plots. When synthesis has completed, physical-only runs
reuse its output. Use the default proxy endpoint `sta` to compare quickly.
Select `to=harden` for signoff, or resume the winning candidate through
`harden` after the session completes.

Use `deterministic` for reproducible proposals. With `step_approval`, review
the current round and run each approved candidate with `ecc_candidate_run`.
Pass the receipt’s `fromStep` and `toStep` as `from` and `to`. Cancel to
decline the round.

Use `managed_llm` with ECC Cloud or set `ECC_TUNE_PLANNER_BIN` to a local
managed planner executable. Round one is deterministic. In later rounds the
executable reads goals, metrics, `options`, and `count` as JSON on stdin and
returns `count` distinct zero-based option indices as a JSON array. Local
`auto` uses that planner when available and falls back to deterministic choices.

Poll `action=status` by `sessionId`, use `list` to rediscover sessions, and use
`cancel` to stop exploration. Stage pruning can stop a trial when its measured
die area exceeds the target after floorplanning. Rolling cleanup removes
completed losing forks and retains their measurements in the receipt. Review
the winning parameter diff and obtain human confirmation before adoption.
