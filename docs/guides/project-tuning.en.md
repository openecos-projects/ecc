# Project tuning with measured PPA

[中文](project-tuning.md) · Read offline with `ecc doc tuning`.

Start with one run to establish a baseline for power, performance, area, elapsed time and memory. As other workspaces finish, find an experiment that changed one parameter, preview what would have to run again and verify the effect in an independent workspace. A single observation can help estimate costs. It cannot identify an optimal value.

`ecc report tuning`, ECOS Studio and ECC Web share the same ECC analysis. The default query is read-only. It leaves the workspace, PDK, configurations and snapshots untouched and starts no EDA tools. Use `ecc report qor` for scoring and gates, and `ecc signoff` for signoff. Project tuning helps you decide what to try next.

## 1. Inspect a run

Run `ecc report tuning` inside a registered workspace. From another directory, supply the project containing `project.json` and a workspace ID.

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE"
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --json
```

Inside the project directory, you can omit the ID when exactly one workspace qualifies. ECC uses uniquely registered direct children named by ID, excluding archived entries, symlinks and external workspaces. Field names below are relative to `[0].quality` in the JSON output.

- Read `scope` and `states` first. A trial ending at STA or EMIR can complete its requested steps while delivery is `not_requested`. Tool failures and existing gate blockers remain separate. Use `findings` and `issues` to locate the step, measured value, threshold or missing evidence.
- `timing` tracks setup and hold separately. Inspect worst slack, TNS, violating endpoints and the responsible corners. `sta_setup_wns` and `sta_hold_wns` are signed worst slacks. They can come from different corners. A negative slack rounded to zero can still represent a violation. Path comparisons require a matching corner and verifiable identity.
- `evidence` covers stage changes, physical verification, power and EMIR. Check structured totals, units and coverage. Samples, preview markers, missing activity and synthetic power models limit interpretation. Correlate hotspots only when coordinates and origins agree.
- `parameters.records` separates defaults, project settings, creation values, current values, executed step records and tool configuration. Pending edits can differ from what actually ran.

### Read the measurements

Default text and `--plain` use the same format. `Measured` lists objectives and bounds first, then available slack, power, area, DRC and LVS data. A dash means unavailable. `Current minus` shows nonzero, comparable changes and trends. Read `comparison` in `--json` for the full record. `--plain` and `--json` are mutually exclusive.

| Metric | How to interpret it |
|---|---|
| `active_std_cell_area` | Last valid `std_cell_area` from placement, CTS, timing optimization or routing in `um^2`. You can minimize it. Check the source step and scope. Filler insertion and later signoff steps leave this measurement intact. |
| `active_std_cell_count` | Last `std_cell_count` from those pre-fill steps. For observation only. |
| `sizer_added_instances`, `sizer_removed_instances`, `sizer_changed_masters` | Sizer insertions, removals and master changes during timing optimization. Read alongside area changes. These counts are observational. |
| `power_analysis_computed_total_uw` | Dynamic plus leakage power from power analysis in `uW`. Synthesis estimates and rounded display totals cannot substitute for this measurement. |

### Decide whether congestion warrants an area change

1. Before routing, inspect `pre_route_early_warning` and `stage_trajectory` in the existing QoR report. These fields belong to `[0].qor` from `ecc report qor --json`. Generating a separate QoR report writes files by default. `WATCH` flags risk and `automatic_stop=false`. Treat `PRUNE` in older reports as a historical warning too. In the absence of an independent blocker, continue to collect routed measurements. A warning, negative slack, early overflow or a single DRC violation alone cannot justify increasing area.
2. Find the latest successful pre-fill step with a valid measurement in `stage_trajectory.points`. Check `step` and `std_ut` against that step’s `effective_std_cell_utilization`. Avoid multiplying area by a growth factor again after sizing has already been measured. Keep the requested `floorplan.core_util`, placement target density and post-fill occupancy separate.
3. After routing, check `route_la_total_overflow` from `routing`, `drc_count` from independent `drc`, LVS and STA across corners. `metrics.lvs_count` and `evidence.physical.lvs.total` represent full totals. Never substitute the length of a marker preview, even one with exactly 100 entries. Missing totals stay unknown. See the [step metrics reference](ecc-step-metrics.en.md) for source rules.
4. New ICS55 PDK v2 projects commonly use core utilization of 0.40–0.50. If no value is specified and utilization controls the outline, 0.45 is a possible baseline. Preserve explicit settings and fixed outlines. A routine reduction requires measured layer-assignment overflow above zero and more than one independent DRC violation. Reduce the current value by 0.05 per trial. Stop if the next step would go below 0.40. Never fall back automatically to 0.10–0.20. Investigate hard blockers first. A tuning preview never changes the outline or runs a trial.

One historical blake2s run had 20,792 cells after synthesis, a 100 MHz clock and core utilization of 0.50. Pre-route severity reached 1.0 against that run’s threshold of 0.35. After routing, worst setup and hold slack across 13 corners were +0.038 ns and +0.088 ns. DRC and LVS totals were zero and Harden completed. Electrical warnings still needed review. Record the warning, any stop decision, routed measurements and delivery status separately.

## 2. Choose objectives and constraints

Use `comparison.catalog` for metric IDs, optimization directions and native units. This example seeks higher setup slack and smaller pre-fill cell area while protecting hold slack. Replace the example lower bound with your project requirement.

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" \
  --compare "$BASELINE" --objective sta_setup_wns --objective active_std_cell_area \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0,"unit":"ns"}' \
  --json
```

- `--compare` names another workspace in this project. A delta is current minus baseline. Choose up to three distinct `--objective` metrics with known optimization directions. Supply up to 16 `--constraint` bounds using `>=` or `<=`. Each metric and operator pair must be unique. A negative margin indicates a violated bound.
- `comparison.points` lists comparability, reasons, measurements and margins. Check RTL, frozen inputs, clock constraints, PDK, models, process corners, flow, tool builds, measurement methods, activity, seeds and budgets. Incompatible conditions stay separate. Missing evidence limits comparisons. ECC omits deltas across incompatible measurements. Reusing the same step generation adds no independent observation.
- Inspect Pareto frontiers within the same evidence category. Treat a multi-parameter experiment as a combined result. Without objectives you can inspect measurements and costs without ranking the workspaces by a goal.
- When execution ranges differ, `comparison.parameterChangeCount` counts known differences only where both runs recorded the parameter. A run ending at STA lacks records for later EMIR settings. With `parameter_evidence_incomplete`, the corresponding `points[].parameterChanges` is `null`. A single displayed difference cannot establish a controlled experiment in this case.

### Worked example with two hold requirements

`timing_opt.hold_margin` is an input to Sizer. `sta_hold_wns` is the worst hold slack measured by STA. Both use ns. Setting a margin cannot guarantee the measured slack.

A picorv32a experiment used 13,962 synthesized cells, ICS55 v2 9T, 100 MHz and core utilization 0.45. The control and trial reused the same first nine steps, then each ran 12 steps from `timing_optimization`. Only the hold margin changed. This table uses the trial as the current workspace and subtracts the control.

| Metric | Control at 0.10 ns | Trial at 0.05 ns | Trial minus control |
|---|---:|---:|---:|
| Worst setup slack across 13 corners | +0.037 ns | +0.599 ns | +562 ps |
| Worst hold slack across 13 corners | +0.095 ns | +0.051 ns | −44 ps |
| Pre-fill standard cell area | 58,603.32 μm² | 56,546.28 μm² | −2,057.04 μm² |
| Estimated total power | 1,055.5826 μW | 1,043.9831 μW | −11.5995 μW |

Die area stayed constant. Both runs had zero DRC and LVS violations and retained electrical warnings. Power estimates used the same activity assumptions. A repeat at 0.05 ns from the same prefix reproduced the 13 corner summaries and 21 metrics. Verify other designs, clocks and placements independently.

To plan from the baseline, make `BASELINE` the current workspace and pass the completed trial ID `TRIAL` to `--compare`. This reverses the sign of the table's deltas. `comparison.baselineId` identifies the comparison workspace. `tuning.selection.workspaceId` can point to a different project run that supports the next trial.

```bash
ecc report tuning --project "$PROJECT" --workspace "$BASELINE" \
  --compare "$TRIAL" --objective sta_setup_wns \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}' \
  --set timing_opt.hold_margin=0.05 --json
```

With a hold floor of 0 ns, these measurements produced `verify_project` for a separate trial at 0.05 ns. The 0.095 ns floor above requires 95 ps. The trial delivers only 51 ps. The preview still has `parameters.preview.valid=true`, but `tuning.action=review_constraints` and `tuning.selection=null`. Keep the original baseline and clear the previous suggestion. Use your project's actual requirements when choosing a trial.

## 3. Understand the next experiment

Read `tuning.action` and `tuning.reasons` before inspecting `tuning.selection`. There is one action per query and at most one parameter change to preview. A selection identifies `key`, `from`, `to` and its source. When the selection is null, review the reasons and leave the preview empty.

| Action | What to do next |
|---|---|
| `resolve_blockers`, `review_evidence` | Inspect existing blockers, execution failures, missing or inconsistent measurements and parameter drift. |
| `select_objectives`, `review_constraints` | Choose metrics and check units, bounds and missing values. |
| `verify_project` | Verify the single change supported by comparable project measurements in an independent workspace. |
| `replay_project` | Check the environment and inputs before reproducing an observation. |
| `inspect_benchmark` | Inspect the matching benchmark release, sample count and single change. Verify it independently on this project. |
| `inspect_reference`, `run_control` | Review relevant references or repeat a controlled baseline to gather project evidence. |
| `review_tradeoffs`, `no_improvement` | Inspect gains, losses and counterexamples. Keep the baseline if the evidence shows no clear gain. |

Project measurements take priority. When ECC selects a project experiment, `comparison.experiments` contains only the corresponding `verify` or `replay` record with the workspace, gains, regressions, repeats and conflicts. All other actions leave this list empty. A candidate must be previewable in the current workspace. Check the current value against the recorded step inputs, look for configuration overrides and verify that the new value satisfies scope and range checks.

Optional benchmark evidence comes from `$PROJECT/analysis/agent_priors.json`. Only a controlled pair with one change and verifiable release, tools, process, parameters and measurement conditions can supply a benchmark preview. Its `workspaceId` is null. Aggregate statistics, QoR diagnoses and defaults can guide inspection. Resolve existing blockers and material evidence conflicts first.

`tuning.references` explains which project measurements, benchmarks, QoR hints or defaults support a selection, conflict with it, were deferred or provide context. `origin` can identify a release or a QoR cause. `samples` gives the sample count when available. The report lists up to 48 references and counts additional ones in `omitted`.

When `tuning.reasons` includes `qor_coupled_parameters`, a QoR recipe changes several parameters together. ECC excludes the group and its individual settings from single-parameter QoR hints. The original diagnosis remains available. Independent, controlled project trials can still be evaluated.

### Check parameter support

Inspect one parameter with `ecc param show "$KEY" --json` or the full catalog with `ecc param list --all --json`. The report’s `parameters.records` also provides `firstAffected` and `support`.

Clients using `ecc param list --plain` can decode each line as before and parse `support_literal` as the same JSON object. The line includes `first_affected` only when the earliest step is known. Missing fields in older catalogs cannot establish native support or consumption. Pass `--project` and `--workspace` to inspect a particular run.

- `firstAffected` is the earliest affected step. Without a project it uses the default RTL2GDS flow. A project uses its selected flow, and an existing workspace uses its actual step ledger. For instance, in the full flow `route.bottom_layer` also affects early floorplanning, so invalidation starts at `pre_floorplan`.
- `support.catalogued` indicates registration in ECC. `native` is `supported`, `unsupported` or `unknown`. A `basis` of `source` and a `sourceVersion` identify an audited native source revision. The audit covers iRT JSON options and Sizer’s Hold margin and RC mode. A known unsupported key disqualifies it from tuning and rejects the whole preview batch with `unsupported_native_parameter`.
- `recommendable` describes static eligibility only. Native interface support still leaves two questions. Did this binary use the setting in this run? Did an independent control show a gain? `consumption=unknown` and `improved=null` leave those questions open. Generated configurations and step records alone cannot answer them.
- `consumption=observed` requires an attempt-specific receipt in the active generation and a match between the stored parameters, generated configuration and native option report. iRT reports its JSON inputs. For Sizer, every successful Hold invocation must agree on the option. Setup and DRV messages, combined logs, older receipts, and fallback RC modes cannot establish the current Hold value. An absent receipt leaves consumption unknown. No tool binary is changed.
- `timing_opt.hold_margin` must be nonnegative in ns. Updating either this margin or `timing_opt.hold_rc_mode` first invalidates `timing_optimization` in the full flow. A zero margin is a valid experiment.
- Sizer VT suffixes, RC corners and calibrated model data are excluded from automatic tuning. Use the applicable PDK data for manual edits. Preview checks the final mode of the entire batch. `global_routing` requires valid layer RC. In `placement` mode you can omit the wire pair entirely. If specified, the corner and both finite positive coefficients are required. Historical unset zeros remain readable. An edit targeting an inactive model returns `parameter_not_applicable` in preview.
- `scope.fullFlow=true` indicates that the assessed range covers the last step. After Harden, a derived workspace may retain the signoff package scope `continued_from_step`. Tuning reports `states.delivery=not_requested` and can use the run for screening and verification. Check the full RTL2GDS signoff package separately before delivery.

Here is an excerpt from the first record of `ecc param show route.RT.-enable_timing --json` on one ECC build. `sourceVersion` identifies the audited ecc-tools revision. Query the current build again after an upgrade.

```json
{
  "param": "route.RT.-enable_timing",
  "firstAffected": "routing",
  "support": {
    "schemaVersion": 1,
    "catalogued": true,
    "native": "unsupported",
    "basis": "source",
    "sourceVersion": "1442fd498386e048527e144857bfc4f11ee4b5d0",
    "consumption": "unknown",
    "improved": null,
    "recommendable": false
  }
}
```

## 4. Preview a change and verify it independently

In Studio or Web, explicitly bring the selected change into a preview. At the CLI, set `KEY` and `VALUE` to the reviewed parameter key and target value. You can also preview your own edit from `parameters.records`.

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" \
  --compare "$BASELINE" --objective sta_setup_wns --objective active_std_cell_area \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0,"unit":"ns"}' \
  --set "$KEY=$VALUE"
```

`--set` previews up to 16 distinct parameters. ECC checks ranges, consuming steps and conflicts between edits targeting the same field. Inspect `parameters.preview.valid`, `errors`, `firstAffected`, `retained`, `affected`, `invalidated` and `cost`. Use the existing managed operations for process and path settings that require a separate update.

Use normal project commands to create an independent trial. Keep other conditions fixed. Query the project again after the run. Compare measured gains against baseline variation, constraints and existing signoff requirements before adoption. Project tuning never starts runs, applies edits, prunes trials, exports results or changes defaults.

### Capture inputs for a reproducible trial

The regular event stream records the ECC build, thread and concurrency limits, and the generation of each successful step. For a controlled experiment, set `ECC_TUNING_VERIFY_INPUTS=1` in both launch processes and use the same PDK root, toolchain and resource limits. The following commands create and run workspaces. Use them only when starting an experiment.

Skip this first run if a baseline already exists.

```bash
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" --workspace "$BASELINE"
```

Preview on the workspace you will fork, keeping the current objectives and constraints. Substitute your own bound and edit in this example.

```bash
ecc param show "$KEY" --project "$PROJECT" --workspace "$BASELINE" --json
ecc report tuning --project "$PROJECT" --workspace "$BASELINE"   --objective sta_setup_wns   --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}'   --set "$KEY=$VALUE" --json
```

Set `FIRST_STEP` from `parameters.preview.firstAffected`. Confirm `valid=true`, a real change, the retained steps, budget and constraints. Skip the fork if the edit has no effect or no known starting step. Use an unused ID for `CANDIDATE`. Proceed only after each command succeeds.

```bash
ecc workspace fork "$BASELINE" "$CANDIDATE" --from "$FIRST_STEP" --project "$PROJECT"
ecc param apply --project "$PROJECT" --workspace "$CANDIDATE" --set "$KEY=$VALUE"
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" --workspace "$CANDIDATE" --resume
```

Inherited steps retain their original generation. Each reused step needs evidence from its own execution. Missing evidence stays visible and ECC keeps older measurements without reconstructing build IDs from today's installation.

With verification enabled, the `run.started` event includes `data.tool_identity_schema=1` and `data.tools` for identified native program contents. `data.process_identity` covers the standard release, technology views and ordered Liberty files. Bind the standard ICS55 v2 root using the process environment `ECC_PDK_ROOT` or `CHIPCOMPILER_ICS55_PDK_ROOT`. Custom models, unrecognized tools or changing files can leave gaps. Launch evidence excludes general system libraries, GPU drivers and the full Python dependency graph. Vectorless power comparisons still describe estimates when the analyzer, constraints and activity mode are verified.

One ICS55 v2 9T full-flow launch read about 2 GB of tool and process files and recorded about 2.3 KB of digests. The optional check avoids extra copies. A normal report query skips those reads. Supported iRT options have a separate small consumption record within the committed routing generation. Execution limits, reporting switches and intermediate exports remain editable and are excluded from PPA trials.

### Rerun from an intermediate step

`--resume` continues at the first unsuccessful step. If the preview confirms `routing` as the starting step and you only need STA, replace the `--resume` line with the following command on the new trial. Choose one entry point. A run ending at STA can lack power and delivery evidence.

```bash
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" \
  --workspace "$CANDIDATE" --from routing --to sta
```

Query the completed trial with the same objectives and constraints and `--compare "$BASELINE"`. Check `scope.completedSteps`, the measurements and `states.delivery`. To isolate the effect of the edit, create a separate control that keeps the old value and runs the same range from the same starting step.

A fork keeps committed results before its starting step. Sealed responses can retain paths from the source workspace. ECC verifies the lineage, generation, manifest and digests before using the trial's local copy. For `Invalid committed design path` or a failed integrity check, inspect `ecc version --json`, the source workspace and any missing or damaged artifacts. Once the source is sound, fork again from a trusted baseline. Leave the responses, manifests and designs in `.generations` intact.

## Estimate elapsed time and memory

The terminal table lists current seconds and peak RSS, historical median seconds and P90 RSS with separate sample counts. `Reference` displays up to three source IDs and counts additional sources, failures and exclusions. For each step, `history.steps` includes `currentSeconds` and `currentPeakRssMiB`. `elapsedSeconds` and `peakRssMiB` each contain count, minimum, median, linearly interpolated P90 and maximum. `sourceIds` and `conditions` explain provenance and limitations.

An independently completed step can contribute a measurement even if a later step failed. Failed, mixed-generation and unverifiable observations stay out of successful distributions. Legacy records may contain time only. With one observation, all percentiles equal that measurement.

For a valid edit, `Preview only` shows affected steps, old and new values and resource totals. `parameters.preview.cost.estimates` lists available measurements in seconds and MiB with their sources. ECC checks what each step actually read and the effective upstream settings. It prefers matching settings (`matched`) and labels other estimates `historical only`. A new fork can use a verified parent prefix for resource estimates after checking the source, artifact digests, inputs and context. PPA comparisons have separate eligibility rules. Invalid edits show parameter keys and error codes.

- `cost.elapsedSeconds` sums the available step medians. Scheduling, load and queueing affect actual wall time.
- `cost.peakRssMiB` is the largest available step P90. Isolated process-tree sampling can miss short peaks or double-count shared pages. Concurrent memory demand can exceed this estimate.
- `coveredSteps` requires both time and memory. `missingSteps` and `Incomplete estimates` identify missing or partial measurements. Unknown values remain null.

## Control history and data updates

By default ECC checks the current workspace and up to 16 others. An explicit baseline and direct source take priority, followed by project registration time. `--history-limit` accepts 1–64. `history` describes sampling, skipped entries and truncation. Unregistered directories and external workspaces stay outside this search.

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --refresh-index
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --clear-index
```

These flags are mutually exclusive and available only through the local CLI. An explicit refresh atomically replaces the summary for this window at `$PROJECT/analysis/ecc-quality-index.v1.json`. Reduce the window if it exceeds 4 MiB. The summary stores workspace IDs, versions, metrics, execution and resource facts and context digests. It excludes netlists, layouts, logs, detailed paths, full configurations and suggestions. Clear removes only a recognized ECC index. Existing workspace analysis artifacts remain the source.

ECC recomputes the report from current evidence on every query. `history.index` distinguishes absent, current, partial, stale and damaged summaries. Recheck provenance after changing EDA builds, models, process, inputs or measurement methods. Keep the workspaces or archives needed for replay. The derived index cannot restore them.

## Optional benchmark updates

A project run, edit preview or resource estimate needs no external benchmark data. To include controlled benchmark observations, run this command at the root of `ecc-benchmark-suite` with a Python interpreter that can import the matching ECC package.

```bash
python3 bench.py calibrate-priors --calibration-results "$CALIBRATION" \
  --tuning-evidence --out "$OUT" --json
```

- Point `CALIBRATION` at a single release’s `calibration_results.json`. Keep the adjacent `calibration_plan.json`, `param_catalog.json` and `runs/<trial-id>/project/<workspace-id>/`. Add `--release ID` if the records lack a `release_id`.
- Choose a separate writable `OUT` directory outside the calibration source, projects and workspaces. After reviewing `$OUT/agent_priors.json`, a project maintainer can place that file at `$PROJECT/analysis/agent_priors.json`. This is independent of refreshing the index. Project tuning never installs priors automatically or follows `ECC_AGENT_PRIORS_PATH` or a path from QoR parameters.
- The read limits are 4 MiB and 4096 single-metric paired records. Verifiable `extensions.project_tuning` observations and evidence digests are required. Legacy `recommended_by_goal` aggregates alone cannot support a preview. Regenerate the data for new tools, PDKs or measurement methods and retain the old records for traceability.

Check `provenance.measurement_basis` and `provenance.calibration_states`. Design size uses `synthesis_cell_count` from successful synthesis. Pre-route risk uses the latest valid step utilization. Final utilization uses `effective_std_cell_utilization` from routing. Area growth uses routed `std_cell_area` divided by `synthesis_cell_area` from synthesis.

Benchmark matching requires exactly one objective and no additional user constraints. One example is `ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --objective sta_setup_wns`. Keep all constraints that your project requires. The two-objective example with a bound above can still use project measurements.

A control and variant must be distinct runs with one changed parameter. The release, build, tools, PDK, baseline settings, metric, unit and measurement context must be verifiable. Only an original release receipt for the same workspace, run, step-results digest and measurement generation can supply missing build details. The variant must improve on both the control and the current workspace for that objective. Uncertain identity, a failed preview or counterexamples at the same setting in the benchmark or project prevent selection. Multiple competing values yield `review_tradeoffs` for manual review.

After replacing a benchmark file, query again and inspect `tuning.action`, `selection`, `reasons` and `decisionDigest`. A benchmark trial has been selected for review only when `action=inspect_benchmark` and `selection.source=benchmark`. A file update can change the decision digest while the project measurements and index stay the same.

## Compatibility and errors

`ecc report tuning` and its alias `ecc report quality` accept the same options and return identical results. Successful `--json` output is a one-element array. `[0].report` remains `"quality"` and `[0].quality.schemaVersion` is 1 with `analysisVersion=ecc.quality/1`. The CLI JSON budget is 4 MiB. Older reports without `tuning` provide observations and references only. Do not prefill from `comparison.nextAction` or old experiment lists.

`comparison.dataDigest` identifies comparison data. `comparison.policyDigest` tracks rules, objectives and constraints. `tuning.ruleVersion` is `ecc.tuning/1`. `tuning.decisionDigest` tracks evidence and the selected action. Changing a bound can change the action while preserving measurements.

A rejected edit returns `parameters.preview.valid=false` with individual errors inside a valid report. Invalid requests, unavailable evidence and concurrent changes return a nonzero exit with `QUALITY_INVALID`, `QUALITY_UNAVAILABLE` or `QUALITY_STALE`. Integrations can pass `workspaceRevision` via the hidden `--expected-revision` option to reject stale previews. ECC checks the project and participating workspaces again before returning. Even a previously missing artifact appearing during a read can cause `QUALITY_STALE`. Reload and retry after concurrent updates.

Studio reads managed workspaces through IPC. Web uses `POST /api/projects/:projectId/workspaces/:workspaceId/quality` for authorized projects. The request accepts `compare`, `objectives`, `constraints`, `overrides`, `historyLimit` and `expectedRevision`. An empty object queries the current report. Stale requests return HTTP 409.

See the [QoR Reference](ecc-qor-ref.en.md), [PPA exploration guide](ecc-ppa-dse-guide.en.md) and [CLI User Guide](ecc-user-guide.en.md).
