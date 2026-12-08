# ECC CLI Guide for Agents

This guide is for coding agents (Codex, Claude Code, and the like) that drive `ecc` for a person: run a flow, find out why it failed, fix the cause, and run again. It covers which output to read, what each kind of failure asks for, and how to dig further without reading whole tool logs. The commands themselves are described in `ecc doc ug`; section numbers below refer to that guide.

## 1. Read records, not text

- Use `--json` with `run`, `status`, `log`, `check` and `doctor` for an array of records, or `--plain` for one `key=value` record per line. `ecc diagnose run --json` returns a single diagnostic object.
- stdout carries only records; diagnostics go to stderr. Do not parse stderr.
- The exit code is part of the answer (§1): `0` success, `1` business failure with an error record (`kind=error`, `error=<code>`), `2` a usage error (fix the command line, do not retry it), `6`/`7` a quality gate failed or is unknown, `20` the workspace is busy, `21` a revision conflict, `22` a stale run process.
- A record with `kind=warning` is a warning that does not change the exit code; read it anyway (section 5).

## 2. Run a flow

```bash
ecc run --json                                    # a fresh project: create `default` and run the preset
ecc run --workspace NAME --json                   # resume an existing workspace
ecc run --workspace NEW_NAME --from STEP --to STEP --json              # a new workspace for a range
ecc run --workspace NAME --only STEP --force --json
```

`ecc run` returns when the run ends. The run record has `status` (`success` or `failed`), `executed_steps`, `run_id` and `events`, the run event log relative to the workspace (§5.4). To follow a long run from another process, pass your own `--run-id <uuid>` so you know the event log in advance, then read it with `ecc log --workspace NAME --events --json` (section 4).

## 3. When a run fails

A failed run record names the failed step and why:

| Field | Meaning |
|---|---|
| `failed_step` | the first step that did not finish |
| `failure_kind` | how it failed (table below) |
| `reason` | one line: the error the step log ends with, or what ECC observed; `Possible reason:` marks an error that may not be the reason |
| `reason_log` | where that line is, `<log>:<line>` |
| `failure_code`, `hint` | when ECC recognized the cause: a stable code and what to do |
| `failure` | (`--json`) the whole record, with up to three evidence lines |
| `log_cmd`, `resume_cmd` | the commands that show the step log and run the flow again |

Act on `failure_kind`; when there is a `failure_code`, follow its `hint` first. A `hint` that starts with `Likely cause, not certain:` and a `Possible reason:` are leads: check them before changing the design.

| `failure_kind` | What it means | What to do |
|---|---|---|
| `input_error` | a design input or setting is wrong (a misspelled top module, a module no RTL file defines, an RTL error, a port the timing file names) | Fix it in the project (`ecc project set …`, the RTL or timing file), then `ecc workspace refresh NAME` and `ecc run --workspace NAME`. Resuming without the refresh repeats the failure: a workspace keeps the inputs it was created with. |
| `missing_tool` | the step's tool is not installed | Run `ecc doctor --json` and tell the person what is missing. Do not retry. |
| `gate_blocked` | the checklist of an earlier step blocks this one | Run `ecc report checklist --workspace NAME` and fix what the earlier step's blocked items say. |
| `cancelled`, `interrupted` | the run was stopped, not the design | `resume_cmd` runs the step again as it was. |
| `tool_error`, `tool_crash`, `outputs_missing` | the tool failed without a recognized cause | Read the evidence (section 4). `resource.out_of_memory`: free memory or lower `[flow] max_parallel_steps`. `step.killed`: the step's process was killed and nothing says by whom; out of memory is likely, not certain, so tell the person before you change the parallelism. Otherwise report the reason and evidence to the person, with the parameter you would change. |
| `engine_error` | ECC itself could not run or record the step | Report it with the reason; it is not a design problem. |

Rules that save runs:

- Never resume an unchanged failure. Only `cancelled` and `interrupted` run again as they were; `ecc diagnose run --json` lists `next_actions` in the order to take them and offers `--resume` only then.
- A parameter change on an existing workspace goes through `ecc param set [STEP:]KEY VALUE --workspace NAME`: it marks the step that reads the parameter and the steps after it for re-run, and `ecc run --workspace NAME` continues from there. `ecc run --set …` applies only when the run creates the workspace.
- A design input change (top, RTL, timing file, PDK) needs `ecc workspace refresh NAME`, or a new workspace.

The recognized codes are listed in §5.4.

## 4. Dig further without reading whole logs

Step logs run to thousands of lines. Ask for the part you need:

```bash
ecc status --workspace NAME --json                      # every step: status, failure, notices
ecc log STEP --workspace NAME --errors --json --limit 20                 # the recorded reason of a failed step, then the step log's error, crash and warning lines, numbered
ecc log --workspace NAME --events --json --level warning                 # what went wrong or needs attention in the latest run
ecc log STEP --workspace NAME --events --json --type step.finished,step.notice
ecc log --workspace NAME --events --json --run-id ID --limit 5           # the last events of one run
ecc diagnose run --workspace NAME --json                # flow, checklist and QoR state, with next_actions
```

Read a whole log (`ecc log STEP`) only when these do not explain the failure, and then around the lines `reason_log` and `--errors` point at.

## 5. A step can succeed and still need attention

- `kind=warning` records after a run record are notices: decisions a step's tool made on its own, such as `place.target_density_ignored` (DreamPlace placed at the design utilization instead of a lower `place.target_density`). The record gives `steps` (steps whose notices say the same share one record), the code in `warning`, and in `reason` what happened and what to change. A setting left at its default produces no such record: nothing needs changing. `ecc status` lists each step's notice codes as `notices`.
- `ecc log --workspace NAME --events --json --type step.metrics` gives each finished step's metrics, and `--type step.parameters` the parameters that did not come from the defaults.
- Check the signoff state before you call a flow done: `ecc signoff check` exits 6 when a required gate failed and 7 when one is unknown; `ecc diagnose run` exits 6 when a required gate failed.

## 6. Commands that change or delete things

Ask the person before you run a command that discards work:

- `ecc run --overwrite` deletes and rebuilds the workspace;
- `ecc workspace delete NAME` removes the registration; add `--delete-directory` to delete its files. `ecc workspace reset-flow NAME` clears run artifacts and resets flow state for a fresh run;
- `ecc workspace refresh` replaces a workspace's inputs, configuration, state and artifacts; with `--force` it also discards edited step configurations.

`ecc project set`, `ecc param set` and `ecc run` change the project or a workspace without discarding results; say what you changed. While a workspace runs, other mutating commands on it wait for the run; with `--no-wait` they return `workspace_busy` (exit 20) instead. Do not stop a run to get past it.
