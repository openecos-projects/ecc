# ECC Parameter Lifecycle

This document is a maintainer- and integration-facing semantic contract for
ECC workspace behavior. It explains how parameter values travel from
declaration to a running step and how persisted state is protected. It is not
a user command reference. For commands and file fields, see the
[CLI Config Reference](ecc-config-ref.en.md) and
[CLI User Guide](ecc-user-guide.en.md).

## Priority matrix

When a **fresh** workspace is created (`ecc run`, `ecc workspace refresh`),
one value per key wins through this precedence (highest first):

| Layer | Source | Applies |
| --- | --- | --- |
| 1 | `ecc run --set key=value` (repeatable) | fresh runs only |
| 2 | `ecc.toml` `[params.*]` | fresh runs only |
| 3 | `ecc.toml` `[design] frequency_mhz` | explicit design frequency |
| 4 | `project.json` `base_design.frequency_mhz` (the design clock frequency only; the manifest carries no other parameters) | manifest projects |
| 5 | schema defaults (`chipcompiler/data/config_params/`, legacy registry templates) | always |

A supplied external timing file supplies the primary clock for timing generation. ECC reports shadowed clock settings when that declaration takes precedence.

The manifest base layer is a floor, not an override: `ecc.toml` and `--set`
values are merged over it, so a declared base value loses to any higher
layer and wins only over the schema default. Manifests written before
`frequency_mhz` existed are still read through their legacy
`base_design.parameters.frequency_max`; tunable parameters are never read from
`project.json` and are set in `ecc.toml` or in each workspace's `params.toml`.

An **existing** workspace reuses its persisted `home/params.toml` and never
re-resolves the matrix:

- `--set` is rejected with `set_requires_fresh_run`;
- `ecc.toml` `[params]` is ignored, with a `params_ignored_on_existing_run`
  warning that discloses `ecc param set --workspace` fix commands for the
  parameters whose `ecc.toml` values differ from the workspace's current
  values;
- changes go through `ecc param set/unset --workspace NAME`, which edits
  `home/params.toml` and refreshes the derived `config/*.json`.

`skip_steps` follows the same convergence: an explicit `ecc.toml`
`[flow] skip_steps` (including `[]`) wins over the `project.json`
workspace entry, which wins over the code default `("diff_opt",)`.
Set `[]` to enable `diff_opt`. When both
surfaces declare different policies, `ecc run`/`ecc check` emit a
`skip_steps_shadowed` warning naming the winning source.

## When parameters take effect

- **Fresh run / refresh**: parameters are baked into the workspace at
  creation — `home/params.toml` is written and `config/*.json` are derived
  from it (plus the PDK). The CLI never rewrites those configs afterwards
  outside the derivation paths.
- **Existing run**: the persisted `home/params.toml` is authoritative.
  Direct reruns preserve user parameters by default (`flow.run` /
  `prepare_workspace_for_rerun(preserve_user_inputs=True)`): step re-executed
  regenerates its config inputs from the current parameters, and steps
  downstream are marked unstarted.
- **GUI runs**: `workspace.open` performs no config refresh. The derived
  configs are refreshed when parameters are saved through the GUI
  (`workspace.step_configuration.update` / `workspace.configuration.update`),
  and before a run whenever the flow holds stale steps, so a GUI session and
  a CLI session converge on the same `config/*.json` for the same
  `home/params.toml`.

## Where a step's parameters are recorded

A Workspace Spec carries structure only (design, inputs, PDK, flow); it holds
no parameters. A new workspace starts from the PDK template and schema
defaults, and parameters are set afterwards with `ecc param set --workspace`
or `apply_workspace_parameters`. Rebuilding a workspace through
`update_workspace_from_spec` carries the stored parameters, the direct config
patch, the per-step values and the baseline journal over; carried values are
revalidated against the new PDK family.

The `ecc` tool owns `macro_placement` (`04_macro_placement_ecc/` with
`lec@synthesis` inserted). The default `macro.engine = "ifp"` runs native C++
iFP on the CPU for analytical, DRC-aware placement without a GPU or DreamPlace.
A non-empty `macro.placements` list from `ecc macro`, Chip Viewer or `ecc.toml`
bypasses both automatic engines. Refresh renders the positions into
`config/macro_location.tcl`. `post_floorplan` uses the configured halo and
blockage settings.

DreamPlace parameters are recorded per step. The macro step resolves a local
DreamPlace config only for automatic placement with `macro.engine = "dreamplace"`.
The workspace file `config/dreamplace_ecc.json` provides the baseline.
The steps placement,
diff_opt, diff_sizing, legalization and timing_optimization's inner
legalization each resolve `<step dir>/config/dreamplace_ecc.json` from it plus
that step's values in `[params.step_params.<step>]`. A DreamPlace parameter is
always set with a step (`<step>:<param>` keys, `--step` on `param apply`,
`[params.step.<step>]` in `ecc.toml`), only on the steps its schema declares,
and a change invalidates from that step only. A step that is not in the
workspace's flow is rejected with `unknown_flow_step`, an unqualified key with
`parameter_step_required`, and a step the parameter does not declare with
`parameter_not_applicable`. Workspace-wide (non-step) parameters invalidate from
the earliest flow step that reads any of their target configs, not only from
the step they declare: `route.bottom_layer` also writes the floorplan db config
(from pre_floorplan). In the full flow, iFP reads `route.top_layer` for
macro protection, so edits invalidate from `macro_placement`.

Each step directory also gets a `params.json` beside `req.json`/`rsp.json`,
written by the step worker after the tool has finalized its config. It lists
every parameter applicable to the step with its `value`, `default` and
`source` (`default`, `ecc.toml`, `cli`, `project.json` or `workspace`) and the
tool-config values those parameters currently hold, keyed by config file and
JSON path; DreamPlace parameters report the step's own value and config. It is evidence for developers and agents to trace a step's inputs;
nothing reads it back. The creation-time layer of each explicit parameter is
persisted in `home/params.toml` under `[params._param_sources]`.

`ecc config --workspace <id>` shows the current workspace parameter values
alongside the project inputs. Step-scoped values use `<step>:<param>` keys,
matching `ecc param show`. Creation-time `--set` records are labelled
`cli (create-time)` when they differ from the current workspace value; they
do not override it. This inspection is read-only and does not write parameter
patches into `project.json`.

## CLI vs GUI

| Concern | CLI (`ecc`) | GUI (ECOS Studio) |
| --- | --- | --- |
| Parameter intent for a spec-mode workspace | `home/params.toml` | `engineering-snapshot.json` `workspaceSpec` |
| Snapshot revision | not consulted on the explicit `--workspace` run path | `workspaceRevision` optimistic concurrency |
| Drift detection | `workspace_spec_drift` warning when `params.toml` is newer than the snapshot | snapshot validation (Studio-side) |
| Overwriting edited `config/*.json` | `ecc workspace refresh` refuses with `derived_configs_modified` (listing the files) unless `--force` | derivation refreshes record a hash manifest (`home/config-derived-manifest.json`) |
| Manifest status write-back failure | `manifest_write_back_failed` error record with a repair command; the run result stands | n/a |

The drift and refresh guards are intentionally one-directional tripwires,
not synchronisation: when they fire, prefer `ecc param set --workspace` (or
editing `ecc.toml` and refreshing) over hand-editing generated files.

## schema versioning

Only current workspace formats are supported. Older files are not migrated;
recreate the workspace with this ECC.

| File | Field | Required version |
| --- | --- | --- |
| `home/params.toml` | `schema_version` | 4 |
| `home/flow.json` | `schema_version` | 3 |
| `home/engineering-snapshot.json` | `schemaVersion` | 7 |

`chipcompiler/data/schema_versions.py` checks the declared version before a
file is loaded. An older version fails with a recreate-workspace error, and a
newer version fails closed rather than being parsed. Invalid snapshots raise
`EngineeringSnapshotError`; unsupported versions report
`snapshot_rebuild_required`.

## Engineering Snapshot payload bounds

`home/engineering-snapshot.json` is a bounded projection, not a container for
full EDA reports. `collect_workspace_projections()` builds a pure artifact
index — identity and availability only; payload bodies and content hashes
never enter the Snapshot (ADR-0010) — plus bounded top-N previews:

| Boundary | Limit | Oversize behavior |
| --- | ---: | --- |
| Artifact index entries | 4096 | snapshot build fails with `EngineeringSnapshotError`; no file is written |
| Signoff checklist source body | 1 MiB | checklist and signoff projections degrade to empty / unavailable |
| Signoff checklist projection items | 512 | snapshot build fails with `EngineeringSnapshotError`; no file is written |
| Serialized Engineering Snapshot | 16 MiB | write fails with `EngineeringSnapshotError`; the previous atomic file remains |
| Timing and hotspot preview entries | 5 each | truncated, with `issuesTruncated` / `hotspotsTruncated` set |

The index never inlines report content: Studio follows an artifact's
workspace-relative `reference` to read and validate the file on demand. Do
not raise the Studio read limit to accommodate a report; keep the report as
an artifact and its body out of the Snapshot.

STA corner detail discovery is independent of the aggregate
`sta_timing_issues.json` projection. ECC indexes at most 32 deterministic
`feature/<process>/<rc>/qor_summary.json` and `timing_paths.json` pairs as
verified artifacts. Studio uses the artifact ID to read and validate one
selected corner on demand; file references and report bodies remain outside
the renderer-facing Snapshot projection.

### Maximum parallel STA corners

Studio's Workspace Flow Setup exposes `sta.max_parallel_corners`, with choices
from 1 to the effective signoff corner combination count and default 1. The count
comes from ECC's parameter catalog and project presets, rather than a fixed GUI
limit (13 combinations by default for `ics55-v2`, 5 for `ics55-v1`). Older runtimes'
catalog limits are also respected. ECC CLI accepts positive integers and caps
actual dispatch at the generated STA JSON's signoff combination count, so reducing
the signoff set cannot launch unnecessary workers. This direct parameter follows ECC CLI validation,
workspace persistence in `home/params.toml`, and configuration regeneration into
the STA JSON's `max_parallel_corners`; GUI code never edits generated JSON.

```bash
ecc param set sta.max_parallel_corners 3 --project /path/to/project --workspace baseline
ecc param show sta.max_parallel_corners --project /path/to/project --workspace baseline
```

The shared ECC tool runtime reads the generated config, not `ECOS_AGENT_STA_WORKERS`.
GUI CLI flows, standalone ECC CLI runs, and Agent flows use the same scheduler.
Linux dispatch also respects CPU count and available memory; other platforms
remain serial. Before adding another worker, the runtime checks `MemAvailable`
and cgroup v2 memory limits, reserving at least 1 GiB or 10% of effective capacity,
whichever is larger. Estimated worker memory starts at the larger of 1 GiB and
twice the parent's RSS, and increases to at least 1.5 times observed worker RSS.
Insufficient or unknown headroom prevents additional dispatch, but an idle
scheduler always allows one corner to proceed. This is a heuristic, not an OOM
guarantee: even one corner can exhaust memory. Existing cancellation, worker
cleanup, and full-corner publication barriers remain in effect.
STA peak-memory reporting includes the simultaneously running corner subprocesses.
