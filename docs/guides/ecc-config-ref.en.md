# ECC Flow Tool Configuration Reference (by step)

In workspace paths, `NN` denotes the step index. Read the actual directory name from the matching `steps[].directory` in `home/flow.json`.

This document consolidates **the tool configuration files actually used by each step of the ECC RTL-to-Harden flow, all of their parameters, and what each parameter means**. The ICS55 examples use the mainline v2 (9T) PDK. See [chipcompiler/tools/*/configs/](https://github.com/openecos-projects/ecc/tree/main/chipcompiler/tools/ecc/configs/) for tool defaults and PDK overrides.

- For command usage, see the [ECC CLI User Guide](ecc-user-guide.en.md) (`ecc doc ug`); to get started from scratch, see the [Tutorial](ecc-tutorial.en.md) (`ecc doc tutorial`)
- Config inspection command: `ecc config <step>` (lists the configuration files actually in effect for that step); parameter inspection/modification command: `ecc param` (see §1.4)

## 0. Configuration System Overview

`sta.max_parallel_corners` is a positive integer (default 5). Set it to `1`
to run corners serially. Concurrency cannot exceed the number of process/RC
corner combinations in the generated STA JSON's
`signoff` list (13 combinations by default for `ics55-v2`).
The parameter catalog reports `[1, null]`, where `null` means no fixed upper bound. Set it with
`ecc param set sta.max_parallel_corners 3 --workspace baseline`. Standard config
refresh writes the value into the STA JSON's `max_parallel_corners`. ECC/Studio's
Linux runtime also limits concurrency based on available CPUs and memory
headroom. Other platforms remain serial. The environment variable
`ECOS_AGENT_STA_WORKERS` no longer overrides this configuration.

### 0.1 Where the configuration files live

Each run's workspace has a shared `config/` directory where the JSON configurations of the non-DreamPlace steps land; **files with the same name are rewritten in place by whichever step runs later** (each step only updates the fields relevant to it). DreamPlace is the exception: `config/dreamplace_ecc.json` is only the workspace **baseline**, and every DreamPlace step writes and reads its own `<step dir>/config/dreamplace_ecc.json`, so no DreamPlace step shares or overwrites another's file (see §1.6):

```
<workspace>/                 # <project>/<id> for fresh/manifest projects; runs/<id> for legacy projects
├── home/
│   ├── params.toml        # schema_version 4; parameter hub (see §1)
│   ├── flow.json          # schema_version 3; step status
│   └── config-derived-manifest.json # hashes from the last config derivation
├── config/                # ← this document's focus: 11 JSON files + Tcl handoff
│   ├── db_ecc.json        # database build (loads LEF/DEF/netlist/LIB/SDC; shared by every ecc step)
│   ├── floorplan_ecc.json # floorplanning
│   ├── cts_ecc.json       # clock tree synthesis
│   ├── routing_ecc.json     # routing
│   ├── drc_ecc.json       # DRC (empty config; rules come from the tech LEF)
│   ├── filler_ecc.json    # filler cells
│   ├── rcx_ecc.json       # parasitic extraction
│   ├── sta_ecc.json       # static timing analysis (multi-corner)
│   ├── sizer_ecc.json     # ECC Sizer hold-pass options
│   ├── dreamplace_ecc.json# DreamPlace baseline; each DreamPlace step resolves its own copy (below)
│   ├── emir_ecc.json      # iEMIR technology-file selection
│   └── macro_location.tcl # macro-placement Tcl handoff (see §1.5; written by macro_placement or the macro.placements parameter)
├── NN_synthesis_yosys/
│   └── data/global_var.tcl  # the synthesis step's "config" (Tcl variables, not JSON)
├── NN_lec@synthesis_kepler_formal/  # inserted RTL-vs-netlist SEC check (data/lec_config.yaml, data/rtl.f)
├── NN_macro_placement_ecc/
│   └── data/macro/floorplan_ecc_macro.json  # iFP runtime inputs
├── NN_placement_dreamplace/
│   └── config/dreamplace_ecc.json  # the step's own DreamPlace config (also
│                                   # diff_opt, diff_sizing, legalization, timing_optimization)
├── NN_timing_optimization_sizer/
│   └── script/<design>.{env_file,cmd_file}  # generated Sizer configuration
└── NN_post_route_lec_kepler_formal/  # post-route LEC step (default engine; YAML config)
```

> `cts.max_fanout` sets the clock-tree buffer fanout limit in `cts_ecc.json`. The generated SDC uses a separate design-wide `set_max_fanout 32 [current_design]` constraint.

### 0.2 Where configuration values come from (generation mechanism)

Configuration files are copied from templates when the workspace is created, then refreshed from three layers of sources (implementation: `init_workspace_config` / `refresh_workspace_config` / `update_step_config`):

```mermaid
graph LR
    A["ecc.toml [params]<br/>/ ecc run --set"] -->|"canonical params + per-step direct-config schema"| B["home/params.toml<br/>(params + config_overrides)"]
    C["PDK description<br/>(data/pdk/)"] -->|"buffers / tap / endcap<br/>site / liberty corners"| B
    B -->|"param→field targets<br/>derive_parameter_configs"| D["config/*.json"]
    B -->|"step_params of the step"| G["&lt;step dir&gt;/config/dreamplace_ecc.json"]
    D -->|"DreamPlace baseline"| G
    E["templates tools/ecc/configs/*"] -->|copies missing default files| D
    F["step scheduling (before each step runs)"] -->|"rewrites input/output paths<br/>and other step-specific fields"| D
```

| Source | What it determines | Example |
|---|---|---|
| Template defaults | Factory values of algorithm parameters | CTS `skew_bound=0.08` |
| User parameters | Legacy-semantic params + all reviewed static tool fields | `floorplan.core_util` → `die_util.utilization`; `cts.skew_bound` → cts JSON |
| PDK | Process-specific cells and libraries | `buffer_type` ← PDK buffers list; STA liberty corners |
| Step scheduling | Input/output paths (chained between steps) | `db_ecc.json`'s `def_path` points to the previous step's output at every step |

> ⚠️ **Do not hand-edit managed files under `config/`**: parameterized JSON fields are re-refreshed from `params.toml` + PDK before a step runs, and macro placement has its own `ecc macro` interface. `home/config-derived-manifest.json` records the managed JSON files and `macro_location.tcl` after each derivation. `ecc workspace refresh` compares them with that record and returns `derived_configs_modified` instead of discarding later edits; use `--force` only when overwriting them is intentional. Workspaces created before this manifest existed have no comparison baseline, so their first refresh proceeds. The proper entry points are `ecc param set`, `ecc macro`, `ecc.toml [params.*]`, or a one-off `ecc run --set`. Workspace input, output, temporary, and generated file paths are not exposed as CLI parameters; PDK content paths use the `pdk.*` parameters (see §1.2).

### 0.3 Which configurations each step uses

Distilled from real `ecc config <step>` output. Each tool package declares the workspace configs its steps read in `STEP_CONFIG_READS` (`chipcompiler/tools/<tool>/__init__.py`), narrowed to fields where a step reads only part of a shared config; parameter invalidation reruns from the earliest step that reads a field the parameter writes:

| Step | db_ecc | Step-specific config | Notes |
|---|---|---|---|
| synthesis | ✓ (`INPUT.lib_path` only) | `global_var.tcl` (Tcl) | Yosys is driven by Tcl variables, not JSON; reads extra Liberty files from `db_ecc.json` |
| lec@&lt;step&gt; | — | engine-generated config | Inserted LEC check (`[flow] insert_steps`); `lec@synthesis` compares the RTL with the synthesized netlist, any other compares the step's netlist with the synthesis one; kepler-formal (YAML); an unproven result fails the step and stops the flow, see §11 |
| pre_floorplan | ✓ | `floorplan_ecc.json` | initial die and core |
| macro_placement | ✓ | `floorplan_ecc.json` (`macro_placer`), `routing_ecc.json` (layer bounds), `macro_location.tcl` | ECC runs iFP by default or preserves a manual handoff (§1.5) |
| post_floorplan | ✓ | `floorplan_ecc.json`, `routing_ecc.json` (layer bounds), `macro_location.tcl` | reads the Tcl macro-placement handoff |
| preplace | ✓ | `sizer_ecc.json` + `sta_ecc.json` (`liberty`) + `routing_ecc.json` (layer bounds) | Sizer reads the MIN-corner Liberty files, the routing layer bounds and its hold-stage settings |
| placement | — | step `config/dreamplace_ecc.json` + `sta_ecc.json` | resolved from the workspace baseline plus the step's own values; timing-driven placement hands `sta_ecc.json` to the native timer |
| diff_sizing | — | step `config/dreamplace_ecc.json` + `sta_ecc.json` | standalone differentiable sizing with its own DreamPlace values |
| cts | ✓ | `cts_ecc.json` | |
| legalization | — | step `config/dreamplace_ecc.json` | baseline plus `legalization.*` values plus legalization forcing |
| timing optimization | ✓ | `sizer_ecc.json` + `sta_ecc.json` (`liberty`) + `routing_ecc.json` (layer bounds) + step `config/dreamplace_ecc.json` | Sizer uses its ECC config and generated scripts, then runs an inner DreamPlace legalization from its own step config; see §6 |
| routing | ✓ | `routing_ecc.json` | |
| filler | ✓ | `filler_ecc.json` | |
| lvs | — | none | tool default behavior |
| drc | ✓ | `drc_ecc.json` (empty) | rules come from the tech LEF |
| antenna_check | ✓ | none | reads `db_ecc.json`; advisory step, so an incomplete analysis does not by itself stop the flow |
| post_route_lec | — | engine-generated config | Post-route LEC on the `filler` netlist (kepler-formal), see §11 |
| rcx | ✓ | `rcx_ecc.json` | corner set decided by the PDK (see §12) |
| sta | ✓ | `sta_ecc.json` + `rcx_ecc.json` | reads the rcx config to align SPEFs |
| power_analysis | — | no explicit step config | the runner reuses `db_ecc.json` internally; not declared in `STEP_CONFIG_READS` |
| emir | ✓ | `emir_ecc.json` | iEMIR technology file; advisory step, see §13.5 |
| harden | — | no step-specific config | the tool reuses `db_ecc.json` internally to locate inputs/outputs, but it is not declared in `STEP_CONFIG_READS`; `ecc config harden` explicitly reports that the step has no configuration |

### 0.4 Workspace analysis scheduling

Execution mode belongs to one workspace and is stored in
`home/flow.json` under `options.execution.step_subprocess`. It is not a project
parameter and is not written to `ecc.toml` or `home/params.toml`.

```bash
# Inspect the saved choice, effective choice, and override source.
ecc workspace execution baseline --project /path/to/project
# Run independent checks sequentially.
ecc workspace execution baseline --project /path/to/project --no-step-subprocess
# Allow independent checks to run concurrently.
ecc workspace execution baseline --project /path/to/project --step-subprocess
# Choose the mode at creation; derive and refresh accept these flags too.
ecc workspace create experiment --project /path/to/project --no-step-subprocess
```

The execution command preserves completed steps and artifacts. Mutations use
the workspace lock; `--no-wait` reports a busy workspace instead of waiting.
`--expected-revision` and `--command-id` support revision checks and safe retries.
Derived and refreshed workspaces preserve the choice when no mode flag is given.
An absent setting allows parallel checks. Steps always execute in isolated workers.
Parallel checks still obey their
dependencies and memory budget; a tool may use its own threads in either mode.

An explicit `ECC_STEP_SUBPROCESS` temporarily overrides the saved workspace
choice (`0` selects sequential checks, other values allow parallel checks). The
override is not saved.

## 1. The Parameter Chain (user-tunable parameters)

### 1.1 Legacy-semantic parameters (12)

Source: `_LEGACY_PARAM_REGISTRY` in [chipcompiler/data/parameter_schema.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/data/parameter_schema.py) (the compatibility section of `PARAM_REGISTRY`; the direct-config parameters are the `config_params/` schemas in §1.2). `chipcompiler/cli/project/params.py` is now only the CLI compatibility facade. These parameters are kept for compatibility; precedence: `--set` > `ecc.toml [params]` > defaults. The "Written to" column shows the tool configuration field each parameter ultimately lands in.

| Parameter | Type / range | Default | Written to (config field) | Meaning |
|---|---|---|---|---|
| `design.frequency_mhz` | float [1e-6, 10000] MHz | 100.0 | synthesis script `clk_freq_mhz` + auto-generated SDC clock period | Target clock frequency |
| `floorplan.core_util` | float [0.01, 1.0] | 0.4 | floorplan `die_builder.die_util.utilization` | Core utilization (area back-calculated as cell area / utilization) |
| `floorplan.core_margin` | float×2 (µm) | [2, 2] (sg13g2: [17.5, 17.5]) | floorplan `die_builder.margin.{left,right,top,bottom}_micron` | Margin from core to die edge [horizontal, vertical] |
| `floorplan.aspect_ratio` | float [0.1, 10] | 1.0 | floorplan `die_builder.die_util.aspect_ratio` | Core width/height ratio |
| `cts.max_fanout` | int [1, 200] | 32 | `cts_ecc.json` → `max_fanout` | Maximum fanout of clock buffers |
| `place.target_density` | float [0.1, 1.0] | 0.4 | dreamplace `target_density` | Global placement target density |
| `place.stop_overflow` | float [0.0, 1.0] | 0.1 | dreamplace `stop_overflow` | Global placement overflow convergence target |
| `place.cell_padding_sites` | int [0, 64] (sites) | 1 | dreamplace `cell_padding_sites` | Cell padding in X (routing congestion relief) |
| `place.routability_opt_flag` | {0, 1} | 1 | dreamplace `routability_opt_flag` | Enable routability (congestion-driven) optimization during placement |
| `route.bottom_layer` | MET1–MET5 | MET2 | route `RT.-bottom_routing_layer` + db `LayerSettings.routing_layer_1st` | Lowest routing layer |
| `route.top_layer` | MET2–MET6 | MET5 | route `RT.-top_routing_layer` | Highest routing layer |
| `sta.max_paths` | int [1, 100000] | 1000 | STA engine parameter (not written to JSON; passed at runtime) | Maximum number of paths per STA timing report |

The `place.*` rows are per-step DreamPlace parameters (§1.6): set them with a step, e.g. `placement:place.target_density`.

### 1.2 Per-step direct-config schemas and PDK paths

`chipcompiler/data/config_params/` keeps a human-reviewed Python schema file for each configuration owner. Every static tool field can be modified via `ecc param`; by default `ecc param list` shows only the legacy parameters and already-overridden fields — use the following commands to inspect the full set of fields, their types, and their JSON targets:

```bash
ecc param list --step cts
ecc param list --step pre_floorplan
ecc param list --all              # full reviewed schema
ecc param list --all --plain      # complete catalog, including the pdk.* path parameters
ecc param set cts.skew_bound 0.05
ecc param set floorplan.phy_placer.well_tap.distance_micron 30.0
ecc param set cts.routing_layer '[4, 5]'
ecc run --set placement:place.num_threads=12
```

Scalars are parsed according to the schema type; list and object values use JSON literals, and arrays are replaced wholesale. Persisted values are written to nested TOML tables, for example:

```toml
[params.floorplan.phy_placer.well_tap]
distance_micron = 30.0

[pdk.overrides]
tech = "prtech/techLEF/N551P6M_ecos.lef"
```

`die_builder` fields such as `die_util` and `margin` remain semantic parameters in §1.1 (`floorplan.core_util`, `floorplan.core_margin`, and `floorplan.aspect_ratio`). The allowed PDK path parameters are `pdk.tech`, `pdk.lefs`, `pdk.libs`, `pdk.gds`, `pdk.mapping_file`, `pdk.sdc`, and `pdk.spef`; `tech/lefs/libs/gds/mapping_file` are PDK content paths resolved against `pdk.root`, while `pdk.sdc`/`pdk.spef` are design data resolved against the **project directory**; supplied paths get file-existence validation. `pdk.root` still uses `ecc pdk set-root`. Workspace built-in paths (the DB's DEF/netlist/output, DreamPlace's input/result directories, per-step temporary directories, and the STA multi-corner liberty structure) are not exposed as CLI parameters.

### 1.3 The parameter hub: params.toml

`home/params.toml` is a schema-versioned document. Current files carry the top-level marker `schema_version = 4`. Older versions, including pre-versioned files and `home/parameters.json`, are rejected with an instruction to create a new workspace. A version newer than the running ECC supports is rejected as `unsupported_schema_version` rather than parsed silently.

The file holds canonical workspace parameters, `config_overrides`, and **result values back-filled after a flow run** (for example actual die/core dimensions and utilization). `config_overrides` is a nested TOML patch generated by the CLI from reviewed schemas and reapplied after PDK and semantic parameter mappings on each workspace refresh.

The file has four sections:

| Section | Contents |
|---|---|
| `[design]` | `name` / `top` / `clock_port` / `frequency_mhz`, matching the project-level `ecc.toml [design]` vocabulary |
| `[pdk]` | `name` / `root` / `config`; `config` is stored workspace-relative and resolved back to an absolute path on load |
| `[flow]` | `preset = "rtl2gds"`, or a `start` + `end` pair (canonical persisted step names only), plus optional `skip_steps`, `lec_engine` and `insert_steps`; when the target is absent, it is derived from the first/last steps of `home/flow.json` |
| `[params]` | canonical flat snake_case parameters; nested values render as subtables (for example `[params.die]`, `[params.floorplan.phy_placer.well_tap]`); `[params.step_params.<step>]` holds the per-step DreamPlace values (§1.6) |

**Identity parameters remain canonical flat keys at runtime, but v4 does not persist them twice**: the seven identity keys `design`, `top_module`, `clock`, `frequency_max`, `pdk`, `pdk_root`, and `pdk_config` are persisted in the human-facing `[design]`/`[pdk]` sections and reconstructed into the flat `[params]` payload when loaded. This keeps `[design]`/`[pdk]`/`[flow]` in the same vocabulary as `ecc.toml` while the runtime parameter hub continues to provide step parameters, `config_overrides`, and back-filled results.

On save, identity fields are rendered only into `[design]`/`[pdk]`. Writes are staged to a temp file and installed with an atomic rename, never through a symlink.

Workspace-local overrides written by `ecc param set KEY VALUE --workspace NAME` also live under `[params]`: the effective parameter value and `config_overrides` together determine the refreshed step configuration, while the `workspace_param_overrides` list records each `key`, its first pre-edit `baseline`, and current `value` for `ecc param diff --workspace NAME`. `ecc param unset KEY --workspace NAME` restores that baseline and removes the local override record; the owning step and its suffix become invalid until they run again. PDK resource paths and references cannot be changed locally; update `ecc.toml` and use `ecc workspace refresh NAME` instead.

### 1.4 Parameter-configuration CLI commands (`ecc param`)

Parameter inspection and modification go through the `ecc param` subcommands (subcommand definitions: [chipcompiler/cli/commands/param.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/commands/param.py); project-scope implementation: [chipcompiler/cli/command_handlers/param.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/command_handlers/param.py), workspace-scope implementation: [chipcompiler/cli/command_handlers/workspace_params.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/command_handlers/workspace_params.py)):

| Command | What it does |
|---|---|
| `ecc param list [--step STEP] [--all]` | List parameters. By default only the §1.1 legacy-semantic parameters plus explicitly overridden direct-config parameters are shown; `--step STEP` filters by group/applies to show the full reviewed schema of that step; `--all` shows the entire reviewed schema (`pdk.*` parameters only appear with `--all --plain` while a flow preset is configured) |
| `ecc param show KEY` | Single-parameter detail: current value / default / source / type / range / write target (`maps_to`, `config_target`, `pdk_target`) and description |
| `ecc param set KEY VALUE` | Validate and write the parameter override (two scopes in the table below); invalid values (out of range, not in choices, wrong type) fail with `invalid_value` and nothing is written |
| `ecc param unset KEY` | Remove the override and fall back to the default (workspace scope restores the pre-edit `baseline`) |
| `ecc param apply [--set KEY=VALUE...] [--unset KEY...]` | Atomically apply a batch of set/unset edits (project scope, or one workspace with `--workspace NAME`; in workspace scope `--step STEP` restricts the batch to that step's parameters). A mid-batch validation failure writes nothing |
| `ecc param diff` | List only parameters that differ from their defaults (workspace scope: local overrides with their `baseline`) |

Options shared by every subcommand:

| Option | What it does |
|---|---|
| `--project DIR` | Select the project directory (defaults to the current directory) |
| `--workspace NAME` | Switch to workspace scope: operate on the named workspace declared in the project.json manifest instead of the project `ecc.toml` |
| `--plain` | Machine-readable `key=value` output (script-friendly); the default is human-readable text |
| `--json` | Record-array output — accepted by `list`, `show`, and `diff` only |

Behavior differences between the two scopes:

| | Project scope (default) | Workspace scope (`--workspace NAME`) |
|---|---|---|
| Written to | `[params.<group>]` or `[pdk.overrides]` in `ecc.toml` (comments and formatting preserved) | `[params]` in `<workspace>/home/params.toml`, plus a `workspace_param_overrides` record |
| When it takes effect | On the next `ecc run` that **creates** a workspace | Immediately refreshes the generated configuration; the owning step and its suffix are marked pending (`from_step` / `invalidated_steps` are reported) and a later `ecc run --workspace NAME` resumes from that step |
| What can be changed | The full reviewed schema (including the `pdk.*` path parameters) | Not `pdk.*` (path changes require editing `ecc.toml` and running `ecc workspace refresh NAME`); a step-scoped value's step must exist in the workspace's persisted flow, otherwise `unknown_flow_step` is reported (a workspace-wide parameter none of whose steps is in the flow is reported as `parameter_not_in_flow`) |
| Precondition | The project must have an `ecc.toml`; a manifest-only project without that file is rejected with `param_requires_ecc_toml` | Must be a managed workspace declared in the manifest (otherwise `workspace_param_requires_managed_workspace`) |
| Undo | `unset` deletes the corresponding key from `ecc.toml` | `unset` restores the `baseline` and removes the override record |

Value parsing: scalars are parsed according to the schema type; list and object values must be JSON literals and arrays are replaced wholesale, e.g. `ecc param set cts.routing_layer '[4, 5]'`.

For one-off overrides use `ecc run --set KEY=VALUE`: it applies only when the workspace is **freshly created** (including `--overwrite`) and is recorded in `home/cli-param-overrides.json`; on an existing workspace it fails with `set_requires_fresh_run` — use `ecc param set KEY VALUE --workspace NAME` or rebuild with `--overwrite` instead.

For full command output examples, see [ECC CLI User Guide §9](ecc-user-guide.en.md) (`ecc doc ug`).

#### Automatic geometry snapshots

`geometry.mode` controls when ECC creates Chip Viewer geometry for physical steps:

| Mode | Behavior |
|---|---|
| `eager` (default) | Write the snapshot during the step. |
| `lazy` | Keep the DEF and visualization data needed to build the snapshot on demand. Opening the step in `ecc chipview` builds or reuses the cached snapshot. |
| `off` | Skip automatic snapshots and layout thumbnails. Replay and clock-tree visualization are inactive, but their stored preferences are preserved. |

`replay.enabled` defaults to `true`. Steps captured by Replay need an immediate
snapshot even in `lazy` mode. To defer the work, disable Replay. For example:

```bash
ecc run --workspace fast --set geometry.mode=lazy --set replay.enabled=false
ecc chipview --workspace fast --step cts --materialize-only
```

Use `ecc chipview --step <step> --materialize-only` to prepare or check the cache
without launching the viewer. `geometry.clock_tree` defaults to `true` and controls
clock-tree visualization for `post_floorplan`, `cts` and `filler` when mode is not `off`.

For an existing workspace, use `ecc param set geometry.mode lazy --workspace default`.
These output settings affect subsequent executions, not completed steps or saved
snapshots. DEF, netlist, GDS, reports, analysis and explicit `ecc defview` still work.

`geometry.snapshot` is a legacy alias: writing `true` selects `eager`, and `false`
selects `off`. Reading it returns `true` for both `eager` and `lazy`. Use one spelling
per layer or batch: conflicting values are rejected. Either spelling of `unset`
restores the same baseline.

### 1.6 Per-step DreamPlace parameters

Every parameter whose primary target is the DreamPlace config (`place.*`, `legalization.*`, the diff_opt and diff_sizing parameters) holds **one value per flow step**. The steps placement, diff_opt, diff_sizing, legalization and timing_optimization's inner legalization each resolve their own `<step dir>/config/dreamplace_ecc.json` from the workspace baseline `config/dreamplace_ecc.json` plus that step's values, and no step rewrites another's file. A parameter can be set only on the steps its `applies` declares (`ecc param show KEY`); legalization takes only the `legalization.*` parameters, and a step-scoped parameter set without a step fails with `parameter_step_required`.

The step is part of the key, `<step>:<param>`:

```bash
ecc param set placement:place.target_density 0.7                  # ecc.toml [params.step.placement.place]
ecc param set --workspace NAME diff_opt:place.timing_sizing_action up
ecc param apply --workspace NAME --step placement --set place.target_density=0.7
ecc run --set placement:place.num_threads=12
```

```toml
[params.step.placement.place]
target_density = 0.7
```

In a workspace the values live in `params.toml` under `[params.step_params.<step>]`, journal records carry their `step`, and a change invalidates from that step only. `route.bottom_layer`/`route.top_layer` stay workspace-wide (unqualified keys). A workspace-wide parameter edit invalidates from the earliest flow step that reads any of its target configs: `route.bottom_layer` also writes the floorplan db config, so it invalidates from pre_floorplan, and `macro_placement` reads `route.top_layer` for iFP macro protection, so changing it invalidates from that step in the full flow.

### 1.5 Macro engine and manual placement (`ecc macro`)

The `ecc` tool owns `macro_placement` (`04_macro_placement_ecc/` when `lec@synthesis` is inserted). The default `macro.engine = "ifp"` runs native C++ iFP for analytical, DRC-aware macro placement on the CPU without a GPU or DreamPlace. To use DreamPlace, set `macro.engine = "dreamplace"` under `[params]` in `ecc.toml`. Only that automatic engine needs a step-local `config/dreamplace_ecc.json`.

`macro.placements` is a JSON array of `{instance, x, y, orientation}` entries with coordinates in microns. Set it through `ecc macro`, Chip Viewer or `ecc.toml`. Workspace creation and refresh render it into `config/macro_location.tcl`. A non-empty list bypasses automatic placement while preserving design load and save. `post_floorplan` fixes the macros from the Tcl file and uses the configured halo and blockage settings. Clearing the list restores the selected engine unless manual placement is mandatory.

| Command | What it does |
|---|---|
| `ecc macro set INSTANCE --x X --y Y --orient ORIENT` | Upsert one instance placement (orientation: `R0`, `R90`, `R180`, `R270`, `MX`, `MY`, `MX90`, `MY90`) |
| `ecc macro remove INSTANCE` | Remove one instance placement; removing the last entry clears the parameter |
| `ecc macro import PATH` | Parse a `placeInstance` handoff file (microns, R-notation; comments and `setInstancePlacementStatus` lines are skipped) and replace the parameter wholesale; an empty file clears the parameter and a malformed statement fails without writing |
| `ecc macro show` | List the placements and the generated Tcl path; workspace scope additionally parses the current Tcl and reports `file_placements` plus `diverged` (whether the file disagrees with the parameter) |

Both `ecc param` scopes apply: project scope (default) stores the list in `ecc.toml` `[params.macro]` and takes effect on the next fresh run or `ecc workspace refresh`; `--workspace NAME` writes `home/params.toml`, regenerates the Tcl immediately, and marks `macro_placement` and its suffix pending. The list is also accepted as a plain JSON parameter, e.g. `ecc param set macro.placements '[{"instance": "u0", "x": 10.0, "y": 20.0, "orientation": "R0"}]'`.

Set `macro.manual_placement true` (parameter id `macro.manual_placement`, exposed under Floorplan in Studio; for example `ecc param set macro.manual_placement true --workspace default`) to make `macro_placement` a hard manual-placement gate. With the flag enabled, the step stops as incomplete unless `macro.placements` is non-empty and the generated `config/macro_location.tcl` contains parseable placements. Complete the layout in Chip Viewer or run an `ecc macro` command, then rerun the step. The gate applies even to a design without hard macros, so leave it off unless hand placement is required.

The file must cover every hard macro in the design — `post_floorplan` fails with the missing instance names otherwise. See [floorplan-flow.en.md](floorplan-flow.en.md) for the handoff format.

### 1.6 Auto-generated SDC

Workspace creation reads the five-field input file selected by `[design].sdc` and generates the corner constraint sets in `origin/pre_CTS/` and `origin/post_CTS/`. The default timing entry points to the pre-CTS TYP/TYPICAL Tcl. CTS and earlier steps select pre-CTS constraints; later steps select post-CTS constraints, with final STA using each configured corner. Complete SDC/Tcl files are no longer accepted: convert their design-specific constraints to the five fields below first. ECC recognizes generated corner scripts by the first-line `# ECC-generated SDC file` marker.

The generated Tcl includes the input file's `primary_clocks` commands, together with the scenario's IO constraints, OCV derates, setup/hold uncertainty, transition limits, and fanout constraints. After loading the design, Python emits only the IO rules selected by the actual iDB's IO-cell presence; no companion `timing_io.tcl` or Tcl branch selects the IO mode. Initial files contain an explicit preparation error until the design is loaded; timing preparation replaces them with complete constraints before execution. For the same corner, pre-CTS and post-CTS rules are identical except that post-CTS adds `set_propagated_clock [all_clocks]` (not for a design without a clock, see 1.8).

### 1.7 Five user-written timing inputs

`ecc init gcd` creates `timing_constraints_template.tcl` in the project root with an active `create_clock` for `clk`/100 MHz and commented examples for the four optional fields. Both `ecc.toml` and `project.json` reference this file. Despite its `.tcl` suffix, this input is **five TOML strings**, not an executable Tcl script; do not `source` it. Only the generated pre/post-CTS scripts are executable Tcl.

Edit `timing_constraints_template.tcl` directly, or select another five-field file with:

```bash
ecc project set design.sdc /path/to/gcd.tcl --project /path/to/project
```

Keep all five keys at the file root, with no `[params.sdc]` header. Write each input between triple **single** quotes to preserve Tcl backslashes, line continuations and `$variables`; leave unused optional fields empty. Substitute real design objects and interface requirements for all examples.

```toml
# 1. Primary clocks: period in ns; 10 ns = 100 MHz (all corners).
# One create_clock per line; the first supplies the flow's main clock.
primary_clocks = '''
create_clock -name CLK_clk -period 10 [get_ports clk]
# create_clock -name CLK_clk_aux -period 40 [get_ports clk_aux]
'''

# 2. Generated clocks: uncomment only after checking the real source/target.
generated_clocks = '''
# create_generated_clock -name CLK_div2 -divide_by 2 \
#     -source [get_ports clk] [get_pins u_div/clk_reg/Q]
'''

# 3. Group only truly asynchronous domains, including their derived clocks.
# Without IO cells, also include each port's VCLK interface clock.
clock_groups = '''
# set_clock_groups -asynchronous \
#     -group {CLK_clk VCLK_clk} -group {CLK_clk_aux VCLK_clk_aux}
'''

# 4. User IO rules run after automatic IO rules; these ns values are examples.
io_constraints = '''
# set_input_delay 0.1 -max -clock CLK_clk [get_ports data_in*]
# set_output_delay 0.0625 -max -clock CLK_clk [get_ports data_out*]
'''

# 5. Exceptions require a design/protocol justification.
timing_exceptions = '''
# set_false_path -from [get_ports reset_n]
# set_multicycle_path -setup 3 -end -to [get_ports data_out*]
# set_multicycle_path -hold 2 -end -to [get_ports data_out*]
'''
```

- Both `origin/pre_CTS/<corner>_<temperature>_<RC>.tcl` and `origin/post_CTS/...` receive these inputs. The primary commands and periods are the same for all corners; corner-specific golden rules remain. Only post-CTS adds propagated clocks.
- Use literal `create_clock -name NAME -period NS [get_ports PORT]`, or `get_pins PIN` for an internal clock. Decimal periods, quoted/braced names, `\\` line continuations, `-quiet` queries, and an optional `-waveform {RISE FALL}` are supported. Keep one declaration per logical line with one literal source and a unique clock name. Primary commands cannot use variables, expressions, wildcards, virtual sources, `-add`, or Tcl control flow; unsupported input is rejected rather than guessed.
- Clock names and explicit port/pin selection are preserved. Without IO cells, ECC creates `V<clock-name>` interface clocks only for port clocks, with matching periods and waveforms; avoid primary names that collide with them. For `CLK_clk`, the interface clock is `VCLK_clk`.
- Execution order: primary clocks, port-based virtual clocks when there are no IO cells, generated clocks, groups, automatic IO, user IO, user exceptions, golden limits, and post-CTS propagation. All five command bodies are preserved. The four optional bodies can use `$corner` and `$rc_para`; whether IO commands replace or add delays depends on their options.
- Fill `primary_clocks` rather than `design.clock_port` / `frequency_mhz`. The first declaration supplies the target and `1000 / period_ns` MHz for single-primary-clock flow metadata. Empty/comment-only primary inputs fail before a new run. This does not add multi-clock optimization to every native tool.
- Every `get_ports` target (and every legacy `clock_list` target without a `/`) must be a port of the top module: synthesis checks them against its netlist, which every later step reads, and fails with `clock target '<name>' of the timing constraints is not a port of top module '<top>'` and the closest port names. `get_pins` targets and a complete user SDC are not checked.
- For these workspaces, `ecc param set design.frequency_mhz VALUE --workspace NAME` and batch edits reject values that differ from the first primary clock. Edit its `-period` in the project's timing input file and create a new workspace to change the frequency; legacy clock-list workspaces still support frequency overrides.
- ECC calculates primary and generated clock periods itself, because the timing engines share no command that reports a generated clock's period. `generated_clocks` therefore takes one literal `create_generated_clock -name NAME -source SOURCE ... TARGET` per logical line, with one of `-divide_by`, `-multiply_by`, `-edges` or `-combinational`; Tcl variables, expressions and other commands are rejected. The master is `-master_clock`, else the only clock declared on `-source`, else the only clock; name it with `-master_clock` when none of these applies, such as a source with several clocks. A second clock on the same target needs `-add` and `-master_clock`. `-source` and `TARGET` take `get_ports`, `get_pins` or a bare name, without wildcards; a port and a pin with the same name are different objects, so a bare name that has clocks on both is rejected unless `-master_clock` names the master. Other commands in user Tcl require support in the consuming tool.
- Creation copies the input file unchanged into `origin/` and stores the parsed values in the workspace's `home/params.toml`. Edit the project input file and create a new workspace to use new constraints; `--resume` does not re-import them. The copied input is data, not a timing-tool entry point.
- To migrate old `[params.sdc]` settings, convert `clock_list` rows to `create_clock` commands and rename the four remaining keys to the names above. Remove that table from `ecc.toml` and set `design.sdc` to the standalone file. `ecc param set sdc.*` is no longer an input interface. Obsolete project parameters are rejected by creation, `ecc check`, and `--resume`; this does not change the workspace's frozen timing inputs.
- Existing workspaces created with a complete SDC/Tcl retain that frozen file. Their phase wrappers source it unchanged, then remove propagated clocks before/at CTS or enable them after CTS. This compatibility does not allow complete SDC inputs for new projects/workspaces.

### 1.8 Designs without a clock (`flow.no_clock`)

A combinational design has no clock port. Run it with `flow.no_clock = true`. ECC also infers no-clock when the project names no clock: no `design.sdc` and an empty `design.clock_port`. The timing template of `ecc init` declares a clock on `clk`, so a project made with it needs both:

```bash
ecc project set flow.no_clock true
ecc project unset design.sdc
```

`ecc rtl import --from-fe` does this itself when ECC-FE reports that the design has no clock (`clock_port_source: "none"` in the handoff manifest) and `design.sdc` is still the unedited template. An edited timing input is kept, with a warning.

In no-clock mode:

- The flow skips `preplace`, `diff_opt`, `diff_sizing`, `cts` and `timing_optimization`. The steps after CTS run without a clock tree; that is expected and is not reported as degraded.
- `design.frequency_mhz` is the delay budget of the design: every path from an input to an output must fit one period, so 100 MHz is 10 ns. Without it, ECC uses 100 MHz. `ecc check` reports the budget and its source (`no_clock_budget_ns`, `no_clock_budget_source`).
- Synthesis takes its ABC delay target from that frequency.
- The generated constraints time the design against a virtual clock: `create_clock -name VCLK -period <1000 / frequency>` without a source, with `set_input_delay 0` and `set_output_delay 0` against it on all inputs and outputs. STA reports setup and hold for the input-to-output paths, and its checklist passes or fails on them. A virtual clock has no tree, so post-CTS constraints do not propagate it.

### 1.9 KLayout GDS signoff (`flow.klayout_signoff`)

After `harden`, ECC can finish and check the full-mask GDS with KLayout: `chip_finish`, `dummy_fill`, `gds_drc`, `density_check`, `gds_antenna` and `gds_lvs`. These steps need KLayout and the PDK's signoff decks, so a run builds them only when the project opts in:

```bash
ecc project set flow.klayout_signoff true
```

- Without `flow.klayout_signoff`, or with `false`, the flow ends at `harden` as before and none of the six steps appear in the run.
- With `true`, the six steps run after `harden`. `flow.skip_steps` can still leave one out, for example `skip_steps = ["gds_lvs"]`.
- `skip_steps = []` only lists no extra skips; it does not opt in to KLayout signoff.
- An enabled step fails, with the reason in the ledger, when KLayout, its PDK deck or its handler is missing. It never passes silently.
- The value must be a boolean; any other value is rejected.

`gds_lvs.mode` picks how LVS treats library cells:

- `transistor` (default) compares every library cell device by device against the PDK CDL.
- `blackbox` compares library cells by their pins only and checks the wiring between them (abstract LVS, the LibreLane default). Use it when the library cells are verified on their own, or when a cell's CDL does not match its layout's device folding.

```bash
ecc param set gds_lvs.mode blackbox
```

## 2. Shared configuration: db_ecc.json

Shared by all ecc tool steps. At step startup it is used to load LEF/DEF/netlist/LIB into the in-memory database (the subflow's "load data" phase). `INPUT.def_path/verilog_path` and `OUTPUT.output_dir_path` are **rewritten before every step run**, implementing the file chain between steps.

| Field | Example value (during the harden step) | Source | Meaning |
|---|---|---|---|
| `INPUT.tech_lef_path` | `…/prtech/techLEF/N551P6M_ecos.lef` | PDK | Process LEF (layer definitions/rules) |
| `INPUT.lef_paths` | `[SVT_lef, LVT_lef, HVT_lef]` | PDK | Standard-cell abstract views. Configure IO LEFs through `pdk.lefs`. |
| `INPUT.def_path` | `NN_sta_ecc/output/gcd_sta.def.gz` | rewritten per step | Input DEF (previous step's layout) |
| `INPUT.verilog_path` | `NN_sta_ecc/output/gcd_sta.v.gz` | rewritten per step | Input gate-level netlist |
| `INPUT.lib_path` | SVT/LVT/HVT SS | PDK | Shared timing libraries. Yosys synthesis excludes HVT. |
| `INPUT.sdc_path` | `origin/pre_CTS/TYP_25_TYPICAL.tcl` | workspace | Default generated timing entry; each step selects its phase/scenario |
| `INPUT.spef` | `""` | PDK/workspace | Pre-set parasitics file (usually empty before RCX) |
| `OUTPUT.output_dir_path` | `NN_harden_ecc/output` | rewritten per step | Output directory for this step's artifacts |
| `LayerSettings.routing_layer_1st` | `MET2` | parameter `route.bottom_layer` | First usable routing layer (affects database layer settings) |

## 3. synthesis (Yosys)

No JSON configuration. Yosys is driven by two Tcl pieces: `script/yosys_synthesis.tcl` (the main synthesis script) + `data/global_var.tcl` (generated on every run — effectively this step's "configuration file"). Contents below are taken from a real run:

| Tcl variable | Example value | Source | Meaning |
|---|---|---|---|
| `top_design` | `gcd` | `ecc.toml design.top` | Top module for synthesis |
| `clk_freq_mhz` | `100` | parameter `design.frequency_mhz` | Target frequency (converted to `clk_period_ps` for timing-driven synthesis) |
| `use_slang` | `false` | runtime detection | Whether to use the slang front end to read SystemVerilog (default is Verilog mode) |
| `slang_extra_args` | `[]` | parameter `synthesis.slang_args` | Extra command-line flags appended to `yosys read_slang` (such as `--ignore-assertions` or `--unroll-limit=100000`) |
| `rtl_file` | `[origin/gcd.v]` | `ecc.toml design.rtl` / filelist | RTL source file list |
| `final_netlist_file` | `output/gcd_synthesis.v.gz` | step scheduling | Output gate-level netlist (consumed by floorplan) |
| `golden_netlist_file` | `output/gcd_Synthesis_golden.v` | step scheduling | Copy of the mapped netlist written after the last netlist transform; no LEC step reads it (`lec@synthesis` reads the RTL, the others the synthesis netlist) |
| `final_netlist_sim_file` | `…_sim.v.gz` | step scheduling | Netlist for simulation (contains SDF-related information) |
| `synth_stat_json` / `synth_check_rpt` etc. | under `report/`, `feature/` | step scheduling | Statistics and check report outputs |
| `keep_hierarchy` | `false` | template | Whether to preserve module hierarchy |
| `dont_use_cells` | `[BENCX* … ICG*]` | PDK/template | Cells banned from synthesis (wildcards) |
| `tie_low_cell/port` | `TIELOX1_9TSVT` / `Y` | PDK | Tie-low cell and its output port |
| `tie_high_cell/port` | `TIEHIX1_9TSVT` / `Y` | PDK | Tie-high cell and its output port |
| `abc_driver_cell` | `BUFX0P5_9TSVT` | PDK | Driver cell assumed by ABC mapping |
| `abc_load` | `200.0` | PDK | Load capacitance for ABC mapping (fF) |
| `lib_stdcell_list` | SVT/LVT | PDK (excluding HVT) | Libraries passed to ABC, DFF and clockgate mapping, including any IO libraries in `pdk.libs` |
| `lib_list` | SVT/LVT | PDK / workspace DB | Models loaded by `read_liberty -lib`. Configured IO libraries describe existing IO instances. HVT remains excluded. |
| `tmp_dir` | `NN_synthesis_yosys/data/tmp` | step scheduling | Intermediate file directory |

The built-in ICS55 configuration loads standard cells by default. For designs
with 3.3 V GPIO, add `IP/IO/lef/IC055L_GPIO3P3V_CDG_6M.lef` to `lefs` and
`IP/IO/liberty/ic055l_gpio3p3v_cdg_ss_v1p08_v2p97_125c_nldm.lib` to `libs`
under `[pdk.overrides]`. Include the standard-cell files in both lists because
each override replaces the entire list. Sizer needs a LEF master for each
Liberty cell. CTS, setup Sizer and post-synthesis STA use the IO library in
`libs`. Final STA and hold Sizer use `sta.liberty` in §13.

Use `synthesis.strategy` (default `DELAY 4`; allowed: `DELAY 0`–`11`, `AREA 0`–`8`, `BALANCE 0`–`7`) to steer Yosys/ABC optimization via `global_var.tcl`. When `synthesis.strategy` is unset, `YOSYS_SYNTH_STRATEGY` is still read as a fallback.

## 4. floorplan (ecc-tools)

All three ECC stages use `floorplan_ecc.json`. `pre_floorplan` marks the configured clock net and builds the initial floorplan with `floorplan_ecc_simple.json`. The iFP macro placer uses a step-local copy in `data/macro/`. Both copies clear `macro_placer.file_path`. Automatic placement writes `config/macro_location.tcl` via `tcl_save`. For manual placements, configuration refresh supplies the file (§1.5).

`post_floorplan` sets `macro_placer.file_path` to the handoff and completes tracks, IO pins, tap cells, PDN, outputs and analysis. For an unmodified iFP handoff, ECC uses `floorplan_ecc_post.json` and enables adaptive spacing, dynamic placement halos and sole-layer blockages by default. It sets `macro_routing_halo` to zero for that run. Manual placement uses the configured halos. On refresh, ECC removes `macro_placer.mode` and uses only `macro_placer.file_path` to select the macro location source. This does not affect IO placer modes.

### ifp (the iFP floorplan engine)

| Parameter | Default | Meaning |
|---|---|---|
| `temp_directory_path` | `data/fp` for pre/post, `data/macro` for macro placement | iFP intermediate data under the step directory |
| `thread_number` | 16 | Number of parallel threads |

### macro_placer (macro placement)

| Parameter | Default | Meaning |
|---|---|---|
| `file_path` | `""` | `post_floorplan` reads `config/macro_location.tcl` through this field |
| `macro_placement_halo` | 3.0 | Placement halo around macros (µm; region where standard cells may not come close) |
| `macro_routing_halo` | 3.0 | Routing halo around macros (µm; region where routing is banned) |

### die_builder (die/core area planning) ★ where user parameters land

| Parameter | Default | Meaning |
|---|---|---|
| `mode` | `die_util` | Floorplan mode: `die_util` = back-calculate size from utilization; `die_size` = give the die size directly |
| `site_name` | PDK → `SC9T_site` | Site name of standard-cell rows |
| `margin.left/right/top/bottom_micron` | parameter `floorplan.core_margin` → 2.0 (140.0 for ICS55 in `io_cell` mode) | Margin from core to die edge (µm) |
| `die_util.aspect_ratio` | parameter `floorplan.aspect_ratio` → 1.0 | Core width/height ratio |
| `die_util.utilization` | parameter `floorplan.core_util` → 0.4 | Core utilization (cell area / core area) |
| `die_size.width/height_micron` | 100.1 / 246.6 | Die size when `mode=die_size` (ignored in `die_util` mode) |

### io_placer (IO pin or IO cell placement)

| Parameter | Default | Meaning |
|---|---|---|
| `mode` | `auto` | `auto` places IO pins automatically; `file` reads IO pin locations from `file_path`; `io_cell` automatically places IO pad cells |
| `file_path` | `""` | IO-pin location file used when `mode=file` |
| `io_layer_list` | `["MET3","MET4"]` | Metal layers allowed for IO pins |
| `io_cell.mode` | `auto` | `auto` lets iFP place the IO ring; `file` places every ring cell from `io_cell.file_path` |
| `io_cell.file_path` | `""` | Required when `io_cell.mode=file`: the IO cell placement file (absolute path) |
| `io_cell.definition` | `{}` (populated automatically for ICS55 in `io_cell` mode) | Inline IO ring definition (corner, power groups, ring cells, fillers, and bondpads) |
| `io_cell.definition_file_path` | `""` | Optional external IO definition JSON (absolute path); overrides inline `io_cell.definition` when set |
| `io_cell.power.target_group_spacing` | 1000.0 | Maximum physical spacing between IO power groups along each die edge in µm; must be positive |
| `io_cell.power.max_signals_per_group` | 16 | Maximum signal IO cells per power group (SSO limit); `0` disables the count limit |
| `io_cell.power.min_groups_per_side` | 1 | Minimum IO power groups placed on each die edge |
| `io_cell.power.groups_per_side` | `{}` | Optional explicit per-edge override (`{"all": N}` or `{"bottom"/"right"/"top"/"left": N}`) |
| `io_cell.vss_filler.enable` | `false` | Replace wide IO filler spans with unbonded VSS ground IO cells (preserving standard fillers at forbidden adjacencies and remainders) |
| `io_cell.vss_filler.master` | `""` | Ground IO cell master for `vss_filler`; empty automatically selects the core ground cell from the active IO definition |
| `io_cell.vss_filler.connect_to_core` | `true` | Opportunistically connect in-projection VSS filler cells to the core `VSS` power ring or mesh |
| `io_cell.auto_resize.enable` | `true` | Allow iFP to enlarge the die when the IO ring does not fit |
| `io_cell.bond_pad.enable` | `false` | Place native wirebond pad overlays during `pre_floorplan` (automatically injects the PDK bondpad LEF and adapts unassigned margins) |
| `io_cell.bond_pad.spread_for_single_row` | `false` | Insert fillers between bondable IO cells to fit single-row bondpads when true; default `false` keeps active IO cells abutted and uses staggered bondpads |
| `io_cell.bond_pad.exclude_instances` | `[]` | IO cell instance names left unbonded when native bondpad placement is enabled |

Configure a project's automatic IO-cell placement through the CLI:

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.io_placer.mode=io_cell \
  --set floorplan.io_placer.io_cell.power.target_group_spacing=1000 \
  --set floorplan.io_placer.io_cell.auto_resize.enable=true
```

These parameters are shared by `pre_floorplan` and `post_floorplan`. For an
existing workspace, add `--workspace <name>` and rerun from `pre_floorplan`.
In `io_cell` mode, ECC embeds the default ICS55 9T IO and bondpad definition
directly in `floorplan_ecc.json` under `io_placer.io_cell.definition` and
reserves a 140 µm core margin on each side (150 µm when
`io_cell.bond_pad.enable` is enabled, or 165 µm when paired with
`pdn_generator.ring`). To use an external definition file instead, set
`floorplan.io_placer.io_cell.definition_file_path` to its absolute path and
check the power nets and pins in `floorplan.pdn_generator.global_connect`.
Load the matching IO LEFs and Liberty files (§3) and include the signal pads
in the RTL.

In `auto` mode iFP deals the signal pads onto the sides in netlist order
(bottom, right, top, left) and fills in power groups and fillers around them.
To choose which pad goes where, place the ring from a file:

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.io_placer.mode=io_cell \
  --set floorplan.io_placer.io_cell.mode=file \
  --set "floorplan.io_placer.io_cell.file_path=/absolute/path/io_ring.txt" \
  --set floorplan.die_builder.mode=die_size \
  --set floorplan.die_builder.die_size.width_micron=1200 \
  --set floorplan.die_builder.die_size.height_micron=1200
```

The file has one line per ring cell; `#` starts a comment:

```text
# instance   edge    offset_um  [master]  [orient]
u_pad_clk    bottom  120.0
IO_VDD_B0    bottom  150.0      PVDD1
FILL_B0      bottom  180.0      PFILL10
```

- `edge` is `bottom`, `right`, `top` or `left`. `offset_um` runs
  counterclockwise from the corner where the side starts: bottom from the
  left, right from the bottom, top from the right, left from the top. The
  first cell on a side starts at the corner cell's size.
- A netlist pad needs only its instance name. A cell the netlist lacks
  (power pad, ring cell, filler) also needs its master. `orient` defaults to
  the side's orientation.
- iFP places the four corners itself. The cells on each side must cover it
  from corner to corner with no gap or overlap, power pads must follow the
  definition's group order and target spacing, and every signal pad in the
  netlist must appear.
- File mode turns off `io_cell.auto_resize`, so fix the die size
  (`die_builder.mode=die_size`). A simple start: run `auto` once and copy the
  placement and die size from its floorplan DEF.

ECC checks before `pre_floorplan` and `post_floorplan` that file mode has
`floorplan.io_placer.mode=io_cell` and an existing file; iFP checks the
contents.

With separate core and IO supplies (e.g. VDD/VSS and VDDIO/VSSIO), also identify
which declared nets feed the core rails and stripes:

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.pdn_generator.core_power_net=VDD \
  --set floorplan.pdn_generator.core_ground_net=VSS
```

ICS55 uses `VDD` and `VSS` by default in `io_cell` mode. Use the core net names
from your `global_connect` configuration. Native iFP requires explicit core
power and ground selection for multiple domains.
Add `--workspace NAME` when changing an existing workspace.

`floorplan.pdn_generator.source_mode` controls how `post_floorplan` exports
`power.ploc`: `"mesh"` (default for core-only blocks) exports top-stripe mesh
intersections, `"io_pads"` (default in ICS55 v2 `io_cell` mode) exports only
the external supply pad landings declared with `"source": {"layer", "anchor_um"}`
(cell-local coordinates on `power_members`/`power_groups` or optional
`pad_sources` in `io_cell_definition.json`; custom definition files must
declare `"source"` explicitly or override `source_mode`), and `"external"`
skips native `power.ploc` generation (requiring an explicit `emir.ploc_file_path`
when running `emir`).

### phy_placer (physical cell insertion)

| Parameter | Default | Meaning |
|---|---|---|
| `well_tap.cell_name` | PDK → `TAPX1_9TSVT` | Well-tap cell |
| `well_tap.distance_micron` | 58.0 | Tap insertion pitch (µm; satisfies well-contact rules) |
| `side_endcap.left/right_cell_name` | PDK → `TAPX1_9TSVT` | Row head/tail endcap cells |
| `edge_endcap.top/bottom_cell_name_list` | FILLCAP/FILL families | Candidate endcap cells for the die's top/bottom edges (chosen by width) |
| `boundary_tap.top/bottom_cell_name_list` | same as above | Candidate tap cells for the die boundary |
| `boundary_tap.rule_micron` | 30.0 | Rule distance for boundary tap insertion (µm) |

### pdn_generator (power distribution network)

For ICS55 (`pdk.name = "ics55"`), `floorplan.io_placer.mode = "io_cell"`
selects the chip-level PDN defaults used by MPW and assembled MPC tops. In
addition to the MET4/MET5 mesh below, it adds T4M2 (width 6, pitch 16, offset
0.5 µm) and RDL (width 35, pitch 90, offset 50 µm), with MET5–T4M2 and
T4M2–RDL connections. IO-pin/MPC-core and other PDK defaults are unchanged.

Explicit `floorplan.pdn_generator.stripe` or `connect_layers` lists replace
their respective defaults; ECC does not append to user lists. `ecc param show`
reports the mode-dependent defaults. The same policy is applied at workspace
creation, refresh, and both floorplan stages; switching back to `auto`/`file`
restores the core defaults unless overridden. No sub-macro LEF or internal
power mesh is changed, and native connectivity checks remain enabled.

| Parameter | Default | Meaning |
|---|---|---|
| `global_connect` | VDD → VDD, VNW and VSS → VSS, VPW | Global connection declaration between power/ground nets and cell pins (`is_power` distinguishes power from ground) |
| `rail` (MET1, 0.3 µm) | see defaults | Layer and width of the standard-cell row power rails |
| `ring` | `[]` | Core power-ring groups (`layers`, `core_offset_micron` or `pad_offset_micron`, optional `name` / `nets` / `extend_to_boundary`) |
| `stripe` (MET4/MET5) | width 1.0, pitch 16.0, offset 0.5 | Power stripes: layer/width/pitch/offset (µm); supports `extend_to_ring` (`true` for a single ring, or ring name) when `ring` is configured |
| `connect_layers` | MET1–MET4, MET4–MET5 | Adjacent-layer via connection pairs for power |

## 5. DreamPlace settings for placement, diff_sizing, legalization and optional macro placement

Each of these steps resolves its own `<step dir>/config/dreamplace_ecc.json` from the workspace baseline `config/dreamplace_ecc.json` and its per-step values (§1.6), then sets `def_input`, `verilog_input`, and `result_dir`. When selected for `macro_placement`, DreamPlace uses `NN_macro_placement_ecc/data/macro`. Standard-cell placement reads the post-floorplan output and uses `NN_placement_dreamplace/data/pl`, `diff_sizing` resolves its own step file (with its own diff-sizing defaults) like every other DreamPlace step, and legalization reads the CTS output and uses `NN_legalization_dreamplace/data/pl`. The tables below group the JSON parameters by function. Defaults come from the template. An asterisk (`*`) marks a mapping to a user parameter.

### Inputs and outputs

| Parameter | Default | Meaning |
|---|---|---|
| `aux_input` | `""` | Bookshelf aux input (optional; LEF/DEF is the usual path) |
| `lef_input` | PDK tech LEF + cell LEFs | LEF input list |
| `def_input` | rewritten per step | Input DEF |
| `verilog_input` | rewritten per step | Input gate-level netlist |
| `result_dir` | rewritten per step | Result output directory |
| `base_design_name` | design name (gcd) | Base name for result file naming |
| `route_info_input` | `default` | Routing information input (for congestion estimation) |

### Pipeline switches (which phases take effect)

| Parameter | Default | Meaning |
|---|---|---|
| `global_place_flag` | 1 | Run global placement |
| `legalize_flag` | 1 | Run legalization |
| `detailed_place_flag` | 1 | Run detailed placement |
| `enable_fillers` | 0 | Do not insert fillers during standalone placement |
| `routability_opt_flag` | 1 `*place.routability_opt_flag` | Routing-congestion-driven placement optimization |
| `timing_opt_flag` / `timing_eval_flag` | 0 / 1 | Legacy timing optimization is off; timing evaluation is enabled |
| `macro_place_flag` | 0 | Enabled when DreamPlace runs `macro_placement` |
| `plot_flag` / `get_congestion_map` / `evaluate_pl` | 1 / 0 / 0 | Plotting / congestion-map export / placement evaluation |
| `dump_global_place_solution_flag` / `dump_legalize_solution_flag` | 0 | Export intermediate solutions |

### Global placement core (★ the main tuning area)

`place.timing_grad_balance_target_ratio` defaults to 0.01. In legacy mode, the first active
timing-gradient step in direct-loss placement, it initializes the outer timing
weight from the timing and wirelength gradient L1 norms, then reuses that weight.
Set it to 0.0 to disable balancing and retain an outer weight of 1.0. The value
is an initial gradient-ratio target, rather than a multiplier on WNS/TNS
coefficients. Standalone `size_only` sizing does not initialize coordinate
gradient balancing; explicit values retain precedence over defaults.
`place.timing_grad_balance_reset_on_restart` defaults to `0`, which preserves
the current timing weight and cached balance state across inflation/GP restarts.
Set it to `1` to reinitialize the timing balance weight after each restart.

`place.timing_opt_coefficients` controls the coefficients used by GP sizing
windows. The default fixes WNS/TNS/cap/slew at 500/5/1/1 with outer timing
weight 1. The following `ecc.toml` configuration matches the defaults:

```toml
[params.step.placement.place.timing_opt_coefficients]
mode = "fixed"
wns = 500.0
tns = 5.0
slew = 1.0
cap = 1.0
```

Fixed mode requires all four finite, nonnegative values and uses outer timing
weight 1.0, so those values are the effective weights. Inherit mode retains
placement's live coefficients and outer weight. Overrides apply during GP S
rounds and are restored on normal or exceptional exit;
standalone `diff_sizing` uses its own configuration. Each window records its
effective values in `sizing.coefficients`.
Switching `mode` to `"inherit"` may retain the fixed preset in the object;
inherit mode always reads the live placement values.

Standalone S50 uses a separate `place.diff_sizing_coefficients` parameter,
also defaulting to WNS/TNS/cap/slew = 500/5/1/1. It applies only to the
`diff_sizing` step with outer timing weight 1. It neither inherits placement's
live coefficients or outer weight nor changes GP S10 windows. Partial overrides
retain the other configured values (or their defaults); all values must be
finite and nonnegative. For example, configure S50 independently at 1000/10/1/1:

```toml
[params.step.diff_sizing.place.diff_sizing_coefficients]
wns = 1000.0
tns = 10.0
cap = 1.0
slew = 1.0
```

For a fresh workspace, use
`ecc run --set 'diff_sizing:place.diff_sizing_coefficients={"tns":10.0}'` to override TNS alone.
For an existing workspace, use
`ecc param set diff_sizing:place.diff_sizing_coefficients '{"tns":10.0}' --workspace NAME`.
S50 retains RRR=3, zero padding and final legalization. Its placement bins
start from the placement 256×256 preset and use the adaptive calculation,
whose cap remains 512×512. The GR route grid follows that adaptive bin count
with die-aspect-ratio adjustment.

`diff_opt` is an optional independent step between placement and `diff_sizing`.
New workspaces skip it by default and still run standalone `diff_sizing`.
Enable it with one parameter in the project's `ecc.toml`:

```toml
[flow]
skip_steps = []  # Enable diff_opt; the default is ["diff_opt"].
```

`skip_steps` replaces the complete skip list; retain any other steps you want
to skip.
Existing workspaces resume their saved ledgers; use a new workspace or
`--overwrite` to apply a different policy.

`skip_steps` (in `ecc.toml`, `home/params.toml`, and `project.json`
`workspaces[].skip_steps`) may name any step of the rtl2gds chain, not only
`diff_opt`, `post_route_lec`, and `timing_optimization`; aliases such as
`synth`, `cts`, and `TimingOpt` are accepted and unknown names are rejected.
`lec` is no chain step (an LEC is inserted with `insert_steps`); a listed `lec`
is ignored, so existing files keep working. An absent key means the code
default `["diff_opt"]`; `[]` runs every step. Whether a selection can run is decided by step capabilities — the design
data each step requires, the design data it can optionally use, and what it
provides:

- An enabled step that lacks required design data is a configuration error:
  `ecc check`, `ecc run`, and workspace creation reject it, with a fix hint
  naming the disabled steps to re-enable (skipping `legalization` and
  `timing_optimization` gives
  `routing requires legal; enable timing_optimization or legalization`).
- A step that lacks only optional data runs with degraded results and is
  reported as a `flow_step_degraded` warning. Skipping `cts` warns
  `route runs with degraded results without clock_tree; enable CTS` (likewise
  for `sta`, `power_analysis`, and `harden`); routing and STA after a skipped
  CTS use the pre-CTS (ideal clock) timing constraints.
- The preset's final step is the flow target and cannot be skipped (`harden`
  for `rtl2gds`, `synthesis` for `syn_sta`), and neither can an explicit range
  start (`home/params.toml` `[flow] start`, `ecc run --from`, `project.json`
  `start_step`). A preset's first step may be skipped: skipping `synthesis`
  enters the run at `pre_floorplan` with the declared
  `[design] netlist` (postSynthesis input mode); the entry step's inputs are
  checked as before.
- Skipping a signoff checker (`drc`, `lvs`, `sta`) leaves no signoff evidence:
  `ecc signoff check` reports that gate as `unknown`, never pass.

`[flow] insert_steps` inserts an LEC check after a design-building step:
`insert_steps = ["lec@synthesis", "lec@cts"]`. It may follow any step from
`synthesis` to `routing` (`filler` has `post_route_lec`); LEC is the only
insertable step, because it changes nothing. The inserted step is named
`lec@<step>` (for example `lec@timing_optimization`) and runs
exactly when its step runs. `lec@synthesis` compares the RTL with the
synthesized netlist (kepler-formal SEC); any other compares that step's netlist
with the `post_route_lec` golden netlist (see §11). It is part of a workspace's flow target (`home/params.toml`), so
adding or removing one needs `--overwrite` or a new workspace; it is declared
in `ecc.toml` only. See the user guide §8.6.

`ecc flow status` lists the preset's steps and checks a selection
(`--enable`/`--disable`/`--insert`/`--remove` try one without writing
`ecc.toml`); `ecc flow edit` picks the steps in a terminal checkbox list (`i`
inserts an LEC), or applies those flags (and `--max-parallel-steps N`)
directly, and after confirmation (or with `--yes`) rewrites `[flow]` with
`preset`, `lec_engine`, `skip_steps`, and `max_parallel_steps` stated
explicitly, plus `insert_steps` when an LEC is inserted. See the user guide §8.6.

`ecc.toml` `[flow] max_parallel_steps` is a positive integer (default 4) that caps
how many independent steps of one stage (the `#` column of `ecc flow status`) `ecc run`
executes at once; `1` runs them one at a time. The engine's memory throttle (at
least 4 GB budgeted per step, 20% of the available memory kept in reserve) can lower
the number further. It is read at run time only: it is never stored in a workspace
(`home/params.toml` and `home/flow.json` do not carry it) and never changes which
steps an existing workspace counts as selected. `ecc config` shows it as
`flow.max_parallel_steps`.

When enabled, `diff_opt` reads the preceding
DEF/Verilog using placement parasitics only. It runs discrete candidate buffering
with three positions per segment and the four ICS55 masters `BUFX8_9TLVT`, `BUFX12_9TLVT`,
`BUFX16_9TLVT` and `BUFX24_9TLVT`. Each round accepts at most one action per net,
then selects the configured fraction of nets by global gradient benefit.
The default joint configuration runs the ten S1+B1 cycles shown below,
with weights 500/5/1/1.
Each buffering round selects 0.1% of candidate-bearing nets. After native
buffer insertion it rebuilds the topology,
runs geometry-only legalization with zero padding, and saves DEF/Verilog and
terminal hard STA. It performs no GP updates and executes the discrete sizing
and buffering phases in tuple order.
Each phase restores its own best objective, with outer timing weight 1.
The PDK must contain
all four masters; missing masters cause an explicit error.

The flow can be selected with an ordered tuple list. The tuple action is `sz`
for discrete sizing or `bf` for typed candidate buffering; `steps` is the
number of discrete rounds and the four coefficients are WNS/TNS/slew/cap.

```toml
[params.step.diff_opt.place]
diff_optimization_mode = "joint"
diff_optimization_flows = [
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
]
```

This is the default configuration when `diff_opt` is enabled: ten S1+B1 cycles.
The list runs once;
repeated S1+B1 cycles are explicit entries. Each S phase performs one discrete
sizing round and each B phase performs one buffering phase.
When selecting sizing-only or buffering-only mode, replace the flow list with
the corresponding actions; a JSON `null` flow list selects the mode's S50 or
B10 shorthand instead.

`diff_opt` uses placement parasitics exclusively; GGR/RRR, route
grid, route-extracted SPEF and post-route RC are rejected as inputs. Configure
it with `place.diff_optimization_mode` and `place.diff_optimization_flows`.

After removing `diff_opt` from `skip_steps`, run it alone with
`ecc run --project PROJECT --workspace NAME --from diff_opt --to diff_opt`;
use `--to diff_sizing` to continue through the separate standalone GR S50 step.
Workspaces run `diff_opt` followed by `diff_sizing` when it is enabled.

Placement sizing windows and `diff_opt` sizing phases also default to LUT
actions. `place.timing_sizing_action="quad"` selects among all four directions
(`size_up`, `size_down`, `vt_slowdown`, `vt_speedup`). Their round counts,
shared budgets and coefficients retain
their own configuration. Set this parameter to `up` or `down` explicitly
to select another action family. Standalone `diff_sizing` uses its own phase
chain, whose explicit action takes precedence.

The number of continuous sizing steps in standalone S50 is controlled by
`place.diff_sizing_continuous_steps`, which defaults to 0. It is the number of
continuous real-size steps before projection to legal cells. Set it to 0 to
start directly from the input masters with logits and `discrete_gradient_topk`;
set it to 3 to run three continuous sizing steps before switching to discrete
sizing.

`place.timing_action_gradient_mode` selects the standalone sizing gradient:
`lut_action` is the default and runs the four-action LUT backward, committing
one legal size/VT neighbor per selected instance; `off` restores the legacy
path. The action path currently requires
`diff_sizing_continuous_steps=0`; it uses real-size coordinates and the S50
stage iteration count as its discrete round budget. It also requires the
active ECC-Tools extension to export `flat_lib_pin_names` in cap-table order;
changing the source alone is insufficient, and the extension must be rebuilt
and loaded for the active Python version. Placement sizing windows,
`diff_opt` sizing and standalone `diff_sizing` all default to this gradient
path.
Because the action path is now the default, setting
`diff_sizing_continuous_steps>0` requires explicitly setting
`timing_action_gradient_mode=off`.

Standalone `diff_sizing` RC selection is controlled by
`place.diff_sizing_timing_rc_mode`, which defaults to `gr` and accepts
`placement` or `gr`. `placement` uses placement parasitics, creates no GR
session, and skips RRR/terminal GR STA; `gr` keeps the frozen GR snapshot plus
RRR3 path. An explicit `place.timing_rc_mode` is also accepted as a
compatibility input, with the dedicated parameter taking precedence.

`place.diff_sizing_optimization_flows` organizes one `diff_sizing` step into
an ordered chain of action phases. Each entry is:

```text
[action, rounds, [wns, tns, slew, cap], selection_percent]
```

`action` is `quad`, `up`, or `down`. `quad` chooses one of the four directions;
`up` chooses between `size_up` and `vt_speedup`; `down` chooses between
`size_down` and `vt_slowdown`. `selection_percent` is the per-round percentage
of sizeable instances, in `(0, 100]` (for example, `1` means 1% and `0.1`
means 0.1%). Each phase uses its own round budget and coefficients, and phases
run in list order. The stage iteration is set to the sum of phase rounds.
For standalone `diff_sizing` in `lut_action` mode, the default `null` expands
to one `quad` phase: 50 rounds with a shared 1% budget per round across all
four directions. Its coefficients come from `diff_sizing_coefficients`
(default `[500, 5, 1, 1]`). The generated step configuration is equivalent to:

```toml
[params.step.diff_sizing.place]
diff_sizing_optimization_flows = [["quad", 50, [500, 5, 1, 1], 1.0]]
```

An explicit phase chain uses its own coefficients and budgets; configure
`up` or `down` explicitly to restrict the action directions.
`timing_action_gradient_mode=off` keeps the legacy path and does not accept
an action phase chain.

Custom chain example:

```toml
[params.step.diff_sizing.place]
diff_sizing_optimization_flows = [
  ["up", 10, [500, 5, 1, 1], 1],
  ["down", 1, [500, 5, 1, 1], 0.1],
  ["quad", 10, [500, 5, 1, 1], 1],
]
```

`place.timing_action_score_objective` selects what the local LUT action score
differentiates. The default `loss` uses the weighted objective from
`place.diff_sizing_coefficients`; with the default
`timing_objective_lane=timing_slew_cap`, the WNS/TNS and cap/slew weights all
enter the objective. Use `timing_only` to compare WNS/TNS alone. `tns` or `wns`
differentiates only that
single metric. The parameter affects action ranking only, not the terminal STA
evaluation after commit.

`place.timing_coeff_growth_factor` multiplies both WNS/TNS coefficients at each
GP density-weight update. The default `1.0` disables growth; values like `1.01` increase the coefficients;
`1.0` disables growth and `0.99` decays them. The factor must be
positive and finite, and cumulative growth is capped at 1000 times the
placement's starting WNS/TNS coefficients. Slew/cap and the outer norm weight
retain their own settings.
Inherit-mode windows read the resulting live coefficients; fixed-mode windows
use their configured values. Standalone `diff_sizing` S50 in `size_only` mode
skips this schedule. For a fresh workspace, configure it with
`ecc run --set placement:place.timing_coeff_growth_factor=1.0` or
`timing_coeff_growth_factor = 1.0` under `[params.step.placement.place]` in `ecc.toml`. For an
existing workspace, use
`ecc param set placement:place.timing_coeff_growth_factor 1.0 --workspace NAME`.

`place.timing_aggregation_mode` selects aggregation for AAT/RAT propagation and
for endpoint rise/fall and timing-check candidates: `smooth` (default) uses LSE,
and `hard` uses max/min. `place.timing_aggregation_tau_ps` is its positive
temperature, defaulting to 2.0 ps; smaller values approach hard max/min, while
larger values spread gradients more evenly. With `smooth`, endpoint WNS/TNS use
the aggregated soft slack, then clamp endpoint slack at zero before summing TNS;
`hard` preserves hard min/max semantics. For example, set the following in
`ecc.toml`:

`place.timing_metric_scope` controls which max timing checks enter the
placement WNS/TNS metric. The default `setup_plus_recovery` includes ordinary
setup and asynchronous recovery checks; `setup_only` is an explicit ablation
that excludes recovery-only endpoints. Recovery checks remain exported by the
STA backend in either mode.

```toml
[params.step.placement.place]
timing_aggregation_mode = "smooth"
timing_aggregation_tau_ps = 2.0
timing_metric_scope = "setup_plus_recovery"
```

| Parameter | Default | Meaning |
|---|---|---|
| `target_density` | 0.4 `*place.target_density` (template 0.4) | Target placement density (lower = looser, friendlier to routing) |
| `stop_overflow` | 0.1 `*place.stop_overflow` | Overflow convergence threshold; stop once met |
| `overflow_reference_mode` | `initial` | Overflow normalization: `initial` freezes GP-entry area; `ordinary` preserves the original PR's area publication behavior, using published native + virtual area when available, otherwise PlaceDB area. Both exclude fillers; normalized overflow also feeds gamma and overflow-based scheduling |
| `density_weight` | 8e-05 | Initial weight of the density term (starting point of auto-adjustment) |
| `inflation_density_weight_scale` | 0.1 | Scale on the Xplace-style `||grad wirelength||_1 / ||grad density||_1` restart ratio after inflation; the default `0.1` reproduces the historical DreamPlace restart scale, `1.0` uses the normalized ratio directly, and smaller values (e.g. `0.001`) keep the restarted density force softer |
| `inflation_filler_consumption_mode` | `filler_first` | How routability inflation consumes whitespace: `filler_first` shrinks filler before raising target density, `proportional` shrinks filler and other whitespace together, and `capacity_only` preserves filler until the placement-area limit |
| `timing_coeff_growth_factor` | 1.0 `*place.timing_coeff_growth_factor` | Multiplier for both WNS/TNS coefficients at each GP density-weight update; 1.0 disables growth; skipped in `size_only` |
| `timing_grad_balance_target_ratio` | 0.01 `*place.timing_grad_balance_target_ratio` | Initial timing / wirelength gradient L1 norm ratio in direct-loss placement; 0.0 disables balancing |
| `timing_grad_balance_reset_on_restart` | 0 `*place.timing_grad_balance_reset_on_restart` | Reinitialize the timing balance weight after inflation/GP restart; 1 reinitializes, 0 preserves the current weight |
| `timing_aggregation_mode` | `smooth` `*place.timing_aggregation_mode` | AAT/RAT propagation aggregation: `hard` or `smooth` (LSE) |
| `timing_aggregation_tau_ps` | 2.0 `*place.timing_aggregation_tau_ps` | Positive temperature in ps for `smooth` mode |
| `timing_metric_scope` | `setup_plus_recovery` `*place.timing_metric_scope` | Max timing checks in placement WNS/TNS: `setup_only` or `setup_plus_recovery` |
| `num_bins_x/y` | 256/256 | Number of density grid bins |
| `global_place_stages[]` | see below | Multi-stage global placement table (multiple entries allowed) |
| `global_place_stages[].iteration` | 3000 | Iteration limit in this stage; convergence can stop earlier |
| `global_place_stages[].learning_rate` | 0.01 | Learning rate |
| `global_place_stages[].learning_rate_decay` | 1.0 | Learning-rate decay |
| `global_place_stages[].wirelength` | `weighted_average` | Wirelength model |
| `global_place_stages[].optimizer` | `nesterov` | Optimizer |
| `global_place_stages[].Llambda_density_weight_iteration` / `Lsub_iteration` | 1 / 1 | Density-weight adaptation step sizes |
| `RePlAce_ref_hpwl` | 350000 | RePlAce reference wirelength (energy normalization) |
| `RePlAce_LOWER_PCOF` / `UPPER_PCOF` | 0.95 / 1.05 | RePlAce energy coefficient lower/upper bounds |
| `RePlAce_skip_energy_flag` | 0 | Skip energy computation |
| `gamma` | 4 | Parabolic wirelength smoothing coefficient |
| `gp_noise_ratio` | 0.0 | Initial placement perturbation ratio |
| `random_center_init_flag` / `init_loc_perc_x/y` | 1 / 0.5 / 0.5 | Center the initial placement, and placement ratios |
| `auto_adjust_bins` | 1 | Auto-adjust the number of bins |

### Routing congestion (routability)

| Parameter | Default | Meaning |
|---|---|---|
| `route_num_bins_x/y` | 512/512 | Congestion evaluation grid |
| `node_area_adjust_overflow` | 0.15 | Overflow threshold that triggers area adjustment |
| `two_stage_density_scaler` | 1000 | Two-stage density scaling factor |
| `max_num_area_adjust` | 5 | Maximum number of area-adjustment rounds |
| `adjust_gpugr_area_flag` | 1 | Use GGR congestion for area inflation |
| `adjust_nctugr_area_flag` / `adjust_rudy_area_flag` / `adjust_pin_area_flag` | 0 / 0 / 0 | Legacy ECC/iRT EGR compatibility / RUDY / pin area adjustment |
| `gpugr_backend` | `auto` | CUDA when both device and extension support it; otherwise parallel CPU `cpu_pr_mt`, using `num_threads` |
| `gpugr_area_adjust_rrr_iters` | 0 | Pattern-routing-only inflation; CPU routing requires 0 |
| `gpugr_area_adjust_congestion_mode` | `max_hv` | Aggregate horizontal and vertical overflow by maximum |
| `l_shape_routability_flag` / `l_shape_update_interval` | 1 / 30 | Enable the L-shape objective / iterations between topology and direction refreshes |
| `l_shape_weight_max_multiplier` | 10.0 `*place.l_shape_weight_max_multiplier` | Cap adaptive L-shape weight growth at this multiple of the first calibrated weight in each calibration epoch; 0 disables the relative cap |
| `area_adjust_stop_ratio` / `route_area_adjust_stop_ratio` / `pin_area_adjust_stop_ratio` | 0.01 / 0.01 / 0.05 | Stop ratios for each kind of area adjustment |
| `unit_horizontal_capacity` / `unit_vertical_capacity` / `unit_pin_capacity` | 1.5625 / 1.45 / 0.058 | Unit routing/pin capacities |
| `max_route_opt_adjust_rate` / `route_opt_adjust_exponent` | 2.0 / 2.0 | Max multiplier / exponent for routing-area adjustment |
| `pin_stretch_ratio` / `max_pin_opt_adjust_rate` | 1.4142 / 1.5 | Pin stretch ratio / max adjustment multiplier |
| `risa_weights` | 0 | Use RISA congestion weights |

GPUGR inherits the workspace `bottom_layer`/`top_layer`. Explicit
`place.gpugr_bottom_routing_layer`/`place.gpugr_top_routing_layer` values on the
placement step (for example under `[params.step.placement.place]`) take
precedence. Other DreamPlace-specific options are exposed as step-scoped
`place.*` parameters (`ecc param list --step placement`).

### Cell padding and boundaries

| Parameter | Default | Meaning |
|---|---|---|
| `cell_padding_sites` | 1 site `*place.cell_padding_sites` | Cell padding in X (placement site widths) |
| `bndry_padding_x/y` | 0 | Boundary padding |

### Macros

| Parameter | Default | Meaning |
|---|---|---|
| `macro_halo_x/y` / `macro_pin_halo_x/y` | 0 | Macro/macro-pin halos |
| `macro_overlap_flag` / `macro_overlap_weight` / `macro_overlap_mult_weight` | 0 / 8e-6 / 1 | Macro overlap handling |

### Timing-driven

| Parameter | Default | Meaning |
|---|---|---|
| `with_sta` / `enable_net_weighting` / `differentiable_timing_obj` | 1 / 0 / 1 | Embedded STA / net weighting / differentiable timing objective |
| `pin2pin_max/min_weight` / `pin2pin_accumulate_weight` / `pin2pin_weight` / `pin2pin_net_weighting` | 50 / 10 / 0.2 / 0.0005 / 0 | Pin-to-pin timing weight parameters |
| `net_weighting_scheme` | `lilith` | Net weighting scheme |
| `max_net_weight` | `inf` | Net weight cap |
| `momentum_decay_factor` / `start_iter` | 0.5 / 0 | Momentum decay / start iteration |

The template enables STA-backed timing evaluation (`with_sta=1`,
`differentiable_timing_obj=1`, `timing_eval_flag=1`) while leaving the legacy
`timing_opt_flag=0`. Treat timing optimization as an explicit opt-in, and use
the reviewed `place.*` timing parameters above rather than assuming the legacy
switch controls all timing behavior.

### Runtime and numerics

| Parameter | Default | Meaning |
|---|---|---|
| `gpu` / `gpu_id` | 0 / 0 | Whether to use the GPU, and the device id (CPU mode is the norm) |
| `num_threads` | 8 | CPU thread count |
| `dtype` | `float32` | Computation precision |
| `random_seed` | 3000 | Random seed (for reproducibility) |
| `deterministic_flag` | 1 | Force deterministic execution |
| `scale_factor` / `shift_factor` | 1.0 / [0,0] | Coordinate scaling/shift |
| `ignore_net_weight` / `ignore_net_degree` | 1 / 100 | Ignore netlist weights / max net degree handled |
| `sort_nets_by_degree` | 0 | Sort nets by degree |
| `detailed_place_engine` / `detailed_place_command` | `""` | External detailed placement engine and command |
| `pin_density` | -1 | Pin-density inflation disabled by default; set a value in (0, 1) to enable it |
| `use_bb` | 0 | Use bounding-box wirelength |

## 6. timing optimization (Sizer)

Timing optimization is a multi-stage subflow: first run setup Sizer with `workspace.pdk.libs`; when `sta_ecc.json` declares a `MIN` corner, run DreamPlace timing-driven detailed placement (Timing-Driven DP) on the setup output to compact wirelength while protecting critical paths, then run a second dual-corner Sizer invocation in `-hold_only` mode loading both the primary corner (`-lib`) and `MIN` corner (`-minlib`), followed by geometry-only DreamPlace legalization (`legalize_flag=1`, `detailed_place_flag=0`) and ECC artifact publishing; when no `MIN` corner is declared, run DreamPlace timing-driven detailed placement directly after setup Sizer and publish the artifacts. `ecc config timing_optimization` lists `db_ecc.json`, `sizer_ecc.json`, and `dreamplace_ecc.json`. The Sizer config controls setup/DRV and hold repair. ECC generates the command lines for both passes.

After the dual-corner hold pass, the final inner DreamPlace legalization keeps `legalize_flag=1` and `detailed_place_flag=0` to protect the repaired hold timing.


`config/sizer_ecc.json` is owned by ECC and is independent of the Sizer repository's command-line defaults. Setup/DRV and hold repair use separate RC maps.

| Field | Default | Meaning |
|---|---:|---|
| `setup_stage.global_routing_rc` | ICS55 `MAX_125/Cworst` map | `timing_opt.setup_global_routing_rc` sets the setup/DRV layer and via RC map in the same units as hold. ICS55 uses 125 °C resistance and minimum-width, minimum-spacing capacitance over substrate. An empty map keeps techLEF RC. Preplace ignores this field. |
| `hold_stage.hold_margin` | `0.1` ns | Additional hold slack margin passed to ecc-sizer's `-hold_margin` option during the FF/MIN hold-only pass. It is only used by that pass and is not a final multi-corner signoff margin. |
| `hold_stage.rc_mode` | `global_routing` | Hold parasitic model: `global_routing` emits a complete per-layer/via `setRCFile`; `placement` is an explicit scalar-RC comparison mode. |
| `hold_stage.global_routing_rc.corner` | `MIN_m40/Cbest` | Source corner label for the per-layer RC map. |
| `hold_stage.global_routing_rc.layers` | ICS55 MET1–MET5 map | Per-routing-layer resistance in ohm/um and capacitance in pF/um. Default capacitances are 0.5 times the ICS55 Cbest source-table values. M6/M7 from the StarRC table are omitted because they are absent from the ECC ICS55 LEF. |
| `hold_stage.global_routing_rc.vias` | ICS55 CT/VIA1–VIA4 map | Per-via/cut resistance in ohm for the active MET1–MET5 stack. CT uses the conservative 30 ohm value for the CT_NP/CT_PP pair. |
| `hold_stage.placement_wire_rc` | ICS55 `MIN_m40/Cbest` scalar values | Explicit placement-RC comparison mode, with resistance in ohm/um and capacitance in pF/um. Default capacitance is also 0.5 times the Cbest source-table value. |

| Generated file or option | Source | Meaning |
|---|---|---|
| `NN_timing_optimization_sizer/script/<design>.env_file` | Sizer `submit/env_base_file` when present, otherwise `-num_vt 1`; plus PDK | Sizer environment: appends tech/cell LEFs (`-lef`), liberty files (`-lib`), and `<sizer-root>/src/sizer_os.tcl` (`-tclFile`) |
| `NN_timing_optimization_sizer/script/<design>.cmd_file` | workspace step + PDK | Sizer command: `-useOpenSTA`, top module, input `-def`/`-v`, `-sdc`, optional `-spef`, and staging output paths |
| `NN_timing_optimization_sizer/script/setup.rc_file` | `setup_stage.global_routing_rc` | For a nonempty map, the setup environment loads layer and via `set_layer_rc` commands without `-corner` via `-setRCFile`. |
| `NN_timing_optimization_sizer/script/hold.env_file` / `hold.cmd_file` | `workspace.pdk.libs` + `MIN` Liberty entries in `sta_ecc.json` | Optional dual-corner (`-lib` + `-minlib`) `-hold_only` pass; default hold mode uses propagated clocks and GR RC |
| `NN_timing_optimization_sizer/script/hold.rc_file` | `hold_stage.global_routing_rc` | Generated `-corner min`-scoped `set_layer_rc`/`set_layer_rc -via` file consumed through `-setRCFile` before GR RC initialization (primary corner keeps Tech LEF unit RC) |
| `config/sizer_ecc.json` | ECC template, optionally overridden by `timing_opt.*` | ECC groups Sizer controls under `setup_stage` and `hold_stage` |
| `data/to/sizer_setup.def.gz` / `sizer_setup.v.gz` | setup Sizer + Timing-Driven DP output | Snapshot consumed by the hold pass; final legalization proceeds only after the hold pass writes its outputs |
| `-min_route_layer` / `-max_route_layer` | `route.bottom_layer` / `route.top_layer` when set | Routing-layer limits passed directly to Sizer |
| `data/to/sizer.def.gz` / `sizer.v.gz` | Sizer output | Staging artifacts consumed by DreamPlace; successful final legalization is then saved as the Timing optimization step output |

The dual-corner hold pass loads both the primary corner (`-lib`) and the `MIN` Liberty group from `sta_ecc.json` (`-minlib`) to repair hold after setup sizing without eroding setup margin. The default `global_routing` mode loads the per-layer/via RC map for the `min` corner through `-setRCFile` (while keeping Tech LEF unit RC on the primary corner) before running GR in the configured routing-layer range; `placement` remains an explicit scalar-RC comparison mode. It is not final multi-corner signoff and is not equivalent to a `MIN/RCbest` SPEF evaluation. Final signoff still runs STA over the complete corner/SPEF combinations declared by `sta_ecc.json`.

For `ics55-v2`, ECC checks whether the selected `MIN` group covers each dual-supply IO family in `pdk.overrides.libs`. For a missing family it searches the primary library’s directory for a matching FF file and adds it to `-minlib` in `hold.env_file`. ECC matches PDK filenames by family, MIN standard-cell core voltage and temperature, and the primary library’s IO-to-core voltage ratio. Explicit `path` and `min_path` entries take precedence. ECC loads `min_path` last. If the match is missing or ambiguous, specify the IO library in the corresponding `sta.liberty` MIN group. This inference applies only to Sizer hold. Configure final STA separately as described in §13.


The runtime root must contain `src/sizer_os.tcl`; ECC discovers it from `CHIPCOMPILER_ECC_SIZER_ROOT` or by walking upward from the `Sizer` binary on `PATH`. `ecc doctor` requires both this runtime root and the Sizer executable. Sizer is required by the complete `rtl2gds` chain; for a fresh or `--overwrite` `rtl2gds` target, `ecc run` also checks it during environment preflight and returns `env_not_ready` before creating the workspace if it is missing. Existing workspaces and `--workspace` reruns skip this preflight and can still fail while executing Timing optimization.

## 7. cts (ecc-tools)

Configuration file `cts_ecc.json`. Sub-phases: load data → run cts → save data → analysis.

| Parameter | Template default | Example (gcd) | Meaning |
|---|---|---|---|
| `skew_bound` | `"0.08"` | 0.08 | Allowed clock skew upper bound (ns) |
| `max_buf_tran` | `"0.5"` | 0.5 | Max transition time of clock buffers (ns) |
| `root_input_slew` | `"0.0"` | 0.0 | Input slew at the clock root (ns) |
| `max_sink_tran` | `"0.5"` | 0.5 | Max slew at clock sinks (ns) |
| `max_cap` | `"0.15"` | 0.15 | Max buffer load capacitance (pF) |
| `max_fanout` | `"32"` | 32 `*cts.max_fanout` | Max fanout of clock buffers |
| `routing_layer` | `[4,5]` | [4,5] | Clock routing layer range (layer indices, MET4–MET5) |
| `buffer_type` | `[]` | PDK → `[BUFX8_9TLVT, BUFX12_9TLVT, BUFX16_9TLVT, BUFX24_9TLVT]` | Candidate clock buffer cells (increasing drive strength) |

## 8. routing (ecc-tools)

Configuration file `routing_ecc.json`; the `RT` group holds the router parameters. Sub-phases: load data → run routing → save data → analysis.

| Parameter | Template default | Example (gcd) | Meaning |
|---|---|---|---|
| `RT.-bottom_routing_layer` | `""` | MET2 `*route.bottom_layer` | Lowest routing metal layer |
| `RT.-top_routing_layer` | `""` | MET5 `*route.top_layer` | Highest routing metal layer |
| `RT.-thread_number` | `"50"` | 50 | Router parallel thread count |
| `RT.-enable_timing` | `"0"` | 0 | Compatibility field. The current native iRT JSON interface does not handle this option. |
| `RT.-output_csv` | `"0"` | 0 | Compatibility field. The current native iRT JSON interface does not handle this option. |
| `RT.-output_inter_result` | `"0"` | 0 | Export intermediate results |
| `RT.-temp_directory_path` | Generated per step | `NN_routing_ecc/data/rt` | Router intermediate data directory |

Run `ecc param show route.RT.-enable_timing --json` to inspect `support` for your version.
Existing `param set` and `param apply` operations still record compatibility fields.
[Project tuning](project-tuning.en.md) excludes known unsupported candidates and returns `unsupported_native_parameter` when previewing such a key.

## 9. drc / lvs (ecc-tools)

- **drc**: `drc_ecc.json` is an empty object `{}` — the check rules come from the tech LEF's layer definitions and rules; there is nothing to tune.
- **lvs**: no configuration file; the tool compares layout against netlist with its default flow (inputs/outputs are chained via `db_ecc.json`).
- **antenna_check**: uses the same post-route physical database input as DRC. ECC writes the native `antenna_check.rpt` report, copies it to `NN_antenna_check_ecc/report/antenna_check.rpt`, and passes the feature path to ecc-tools through `-step_json`; ecc-tools writes the structured `feature/antenna_check.step.json` file. The JSON uses `schema_version: 1`, identifies the step as `antenna_check`, records `antenna_check.violation_count` and diagnostic counters, and includes detailed entries in `violations`. A successful ECC step requires both the native report and the structured JSON file; the signoff checklist checks the canonical report as a non-blocking report item.

The native interfaces accept the output path as follows:

```python
ecc.check_antenna(config_dict={"-step_json": "/path/to/antenna_check.step.json"})
```

```tcl
check_antenna -step_json /path/to/antenna_check.step.json
```

Both steps' sub-phases are: load data → run DRC/LVS → save data → analysis.

## 10. filler (ecc-tools)

Configuration file `filler_ecc.json`. Sub-phases: load data → run filler → save data → analysis.

| Parameter | Default | Meaning |
|---|---|---|
| `-min_filler_width` | 1 | Minimum filler width allowed to fill (in sites; gaps smaller than this are left unfilled) |

## 11. LEC steps (kepler-formal)

These steps have no reviewed JSON schema or `ecc param` fields. kepler-formal is
the only LEC engine: `[flow] lec_engine` accepts `kepler_formal`, its default.
The Yosys (`yosys_lec`) and dual (`lec_dual`) engines were removed; a workspace
whose ledger records one of them is a `flow_mismatch` and must be recreated
(`--overwrite` or a new workspace).

| Step | Step directory | Generated configuration | Reports |
|---|---|---|---|
| `lec@<step>`, `post_route_lec` | `<NN>_<step>_kepler_formal/` | `data/lec_config.yaml`, `script/run_lec.yaml` | `report/equiv_status.rpt`, `report/run_lec_status.rpt`, `report/miter_log.txt` |

Every LEC step uses the result contract `output/<design>_<step>_result.json`: `status` is `proven` or `incomplete`, and the file records the golden and gate files' path, SHA-256, and size plus the report paths. A proof is accepted only while those identities still match the current files; an unproven or stale result fails the step.

| Item | Content |
|---|---|
| `lec@synthesis` input | The golden side is the RTL Synthesis read: its filelist, else its RTL file; the gate is the synthesized netlist. kepler-formal reads RTL only for sequential equivalence, so the config is `format: sv2v`, `verification: sec`, with no reset sequence. The RTL is passed as `sv_design1_flist` through a generated `data/rtl.f` that defines `SYNTHESIS` as Synthesis does and nests a filelist with `-F`, so its relative sources and `+incdir+` resolve against its own directory. The result records the identity of every file reading the RTL reads: the RTL file, or the filelist with its sources, the files under its include directories and each filelist it nests with `-F`, plus every file they `` `include `` (every file of that name in the including file's directory or an include directory, whichever the front end picks). Paths resolve as the operating system opens them, symbolic links followed. Editing any of them makes the proof stale; When the files the RTL reads cannot be identified (a filelist option other than `-F`, `+incdir+`, `-I`/`--include-directory`/`--isystem` and `+define+`, such as `-f`, `-v`, `-y` or `--libmap`; a path with an environment variable; an `` `include `` of a macro), the step fails before kepler-formal runs and names the entry. |
| `post_route_lec` input | Golden priority: explicit step override → `design.golden_netlist` → synthesis-mapped netlist → original input. The `filler` output netlist is the gate (`NN_filler_ecc/output/<design>_filler.v.gz`). It sits after `antenna_check` and before `rcx`; post-route LEC is the only exception to checker-result chaining. |
| Other `lec@<step>` input | Golden as for `post_route_lec`; the gate is the output netlist of the step it follows (any step from `pre_floorplan` to `routing`). The steps after it keep reading that step. Netlist checks are combinational (`format: verilog`, `verification: lec`). |
| Signoff | A current `status=proven` counts toward the signoff checklist; post-route LEC results go into the signoff package under `final/reports/post_route_lec/`. Inserted LEC results stay in their step checklists. |

How strong `lec@synthesis` is: in our tests kepler-formal's SEC caught mutations
of a small registered design, but proved three hand-made RTL mutations of `gcd`
(one inverted the 16-bit `resp_msg` output) equivalent to the netlist of the
correct RTL, while it caught the same inversion made in the netlist. Treat a
pass as weaker evidence than the netlist checks.

Check synthesis against the RTL with:

```toml
[flow]
preset = "rtl2gds"
insert_steps = ["lec@synthesis"]
```

The `synthesis_lec` preset runs Synthesis and `lec@synthesis` alone.

## 12. rcx (ecc-tools)

ECC builds `rcx_ecc.json` from tool defaults and PDK overrides. Native iRCX reads the layer `mapping_file` and the explicit `corners` array. Each entry specifies a name, temperatures, process file and capacitance table. Relative input paths resolve under the PDK root.

| Parameter | Template default | Example (gcd) | Meaning |
|---|---|---|---|
| `thread_num` | 64 | 64 | Extraction parallel thread count |
| `output` | `/rcx_ecc/output` | `NN_rcx_ecc/data` | Output directory for extraction results (SPEF) |

Output SPEFs are named `<design>_<RCcorner>_<temp>C.spef` (e.g. `gcd_Cworst_125C.spef`); the corner set aligns with STA's `signoff` (the STA step validates SPEF completeness against sta_ecc.json).

## 13. sta (ecc-tools)

Configuration file `sta_ecc.json`, made of two parts: `liberty` (corner → liberty list) and `signoff` (the signoff corner combinations). Relative Liberty paths and the template's legacy `/IP/...` paths are resolved under the PDK root on config refresh; other absolute paths, including external macro libraries, remain unchanged. Sub-phases: load data → run sta. The `STA max paths` parameter (default 1000) is passed to the engine directly at runtime and does not land in this file.

| Field | Example (gcd@ics55) | Meaning |
|---|---|---|
| `liberty[].corner` | `MAX` / `WCL` / `TYP` / `MIN` / `ML` | Timing corner type (slow / worst-cold / typical / fast / fast-hot library groups) |
| `liberty[].temperature` | 125 / -40 / 25 / -40 / 125 | Standard-cell group temperature (°C), used to select the SPEF; does not override IO library characterization temperatures |
| `liberty[].path` | HVT + LVT + SVT | Liberty files for this corner (PDK-relative paths auto-expanded) |
| `liberty[].rc_corner` | `Cbest` (optional) | Select this complete library group for the PVT/RC pair ahead of the PVT-only default; groups for one PVT must have the same temperature |
| `liberty[].min_path` | `[]` (optional) | Early/min macro models paired with late/max models in `path`; do not repeat ordinary standard-cell libraries |
| `signoff[0]` | MAX and WCL × [Cworst, RCworst], TYP × [TYPICAL], MIN and ML × [Cworst, RCworst, Cbest, RCbest] | 13 default Liberty × RC combinations for `ics55-v2` |

The 13 default ICS55 signoff scenarios include two MAX (SS, 1.08 V, 125°C),
two WCL (SS, 1.08 V, -40°C), one TYP (TT, 1.2 V, 25°C), four MIN
(FF, 1.32 V, -40°C) and four ML (FF, 1.32 V, 125°C) scenarios.
Overriding `sta.signoff` changes the analyzed set, not the libraries used by
synthesis, CTS, Sizer, or other earlier stages.

`power_analysis` runs iPW once per signoff item. TYP/TYPICAL keeps the nominal
`data/pw` outputs and `report/power_analysis.rpt`. Every item also publishes
`report/<corner>_<temp>/<rc>/power.rpt` and `feature/<corner>_<temp>/<rc>/power_summary.json`.
Harden exports all selected combinations and retains TYP/TYPICAL as the default
model entry. Both steps require TYP/TYPICAL; list order does not change that selection.

ics55 corner naming: `Cworst/Cbest` = worst/best capacitance; `RCworst/RCbest` = worst/best for both R and C; `TYPICAL` = typical.

For 3.3 V GPIO, add the matching
`IP/IO/liberty/ic055l_gpio3p3v_cdg_<PVT>_nldm.lib` to each `sta.liberty`
group. Use `ss_v1p08_v2p97_125c` for MAX, `ss_v1p08_v2p97_m40c` for WCL,
`tt_v1p20_v3p30_25c` for TYP, `ff_v1p32_v3p63_m40c` for MIN and
`ff_v1p32_v3p63_125c` for ML. Keep the standard-cell libraries in each
group because `sta.liberty` replaces the entire default list.

An assembled top also needs its macro libraries in `sta.liberty`; listing them
in `pdk.overrides.libs` does not populate final STA. Harden characterizes each
selected PVT/RC scenario using its actual libraries, timing constraints and SPEF,
then writes `output/timing_models/<PVT>_<temperature>/<RC>/<top>.lib` (max) and `<top>_min.lib`.
`timing_models/manifest.json` records the models and their input provenance.
The existing `output/<design>_harden.lib` remains the TYP/TYPICAL model.

The manifest records both `path` and `min_path`. Native STA selects delay
families by analysis type, retaining setup/recovery from max and hold/removal
from min. Cells without an explicit min override keep their ordinary library
for both analyses. A max-only macro model does not establish hold coverage.
This interface covers final STA and Harden, not optimization snapshots, which
do not yet support paired models. Complete handoff is not proof of equivalence
to flattened timing; review the source constraints and extracted path coverage.

For RC-specific macro models, add complete groups with `rc_corner`, for example:

```json
{"corner":"MIN", "temperature":-40, "rc_corner":"Cbest",
 "path":["/pdk/ff_std.lib", "/pdk/ff_io.lib", "/core/timing_models/MIN_m40/Cbest/core.lib"],
 "min_path":["/core/timing_models/MIN_m40/Cbest/core_min.lib"]}
```

Set the full list with `ecc param set sta.liberty '<JSON-list>'`; select
`--workspace` when updating an existing workspace. An exact PVT/RC group replaces
the PVT-only group for that scenario, so include all standard-cell, IO and macro
libraries. Without an exact match, the PVT-only default is used. Duplicate
groups are rejected, not resolved by list order. Never relabel a TYP model as MIN.

For each corner, ecc-tools splits the reports by path type (`NN_sta_ecc/report/<lib_corner>_<temp>/<RCcorner>/`):

| File | Description |
|---|---|
| `qor_summary.rpt` | Timing quality summary |
| `timing_max_{in2out,in2reg,reg2out,reg2reg}.rpt` | Setup reports (by path type: input-to-output / input-to-register / register-to-output / register-to-register); **signoff requires all 4** |
| `timing_min_{in2out,in2reg,reg2out,reg2reg}.rpt` | Hold reports (same split; not required for signoff) |

Power is produced by the separate `power_analysis` iPW step, not by each STA
corner. The nominal outputs use the TYP/TYPICAL signoff item's Liberty and SPEF. Its native outputs are
`NN_power_analysis_ecc/data/pw/power_reporter/power.rpt` and
`NN_power_analysis_ecc/data/pw/power_reporter/instance_power.tsv`; ECC atomically
copies the report to `NN_power_analysis_ecc/report/power_analysis.rpt`, derives
`NN_power_analysis_ecc/feature/power_analysis.step.json` from the report for QoR, and
stores the payload under its `power_summary` key. The signoff checklist also
checks the canonical report. The legacy
`NN_power_analysis_ecc/feature/power_summary.json` is retained as a compatibility
fallback. The step artifact has no
duplicate top-level `metrics` object. When
present, the signoff package includes the report once at
`final/timing/power/power.rpt`.

### 13.5 emir (iEMIR)

`emir_ecc.json` exposes `technology_file_path`, `ploc_file_path`, and
`supply_ground_nets`. Set the absolute path to an existing process technology
file for the selected PDK and corner. A run that includes `emir` fails before
tool execution if the field is empty or still points to the legacy
`config/ics55_synthetic.tech` copy. Workspace creation and runs that exclude
`emir` do not require this file.

```bash
ecc param list --step emir
ecc param set emir.technology_file_path /path/to/process.tech
ecc param set emir.technology_file_path /path/to/process.tech --workspace NAME
# For a flow entered after floorplanning, supply its matching PLOC explicitly.
ecc param set emir.ploc_file_path /path/to/power.ploc --workspace NAME
# Only after confirming these DEF net pairs against the design's power plan:
ecc param set emir.supply_ground_nets '{"VDD":"VSS","VDDIO":"VSSIO"}' --workspace NAME
```

iEMIR consumes the routed database from the preceding flow, the post-floorplan
PDN location file (`NN_post_floorplan_ecc/output/power.ploc`), and
the per-instance power from `power_analysis`. On designs with an IO ring, iEMIR
models IO-ring abutment and terminal sheet resistance directly from LEF PG pin
geometry and DEF connectivity without reading GDS. An empty `ploc_file_path` keeps
this upstream lookup. A nonempty value overrides it, allowing an imported
floorplan's PLOC to be used in a separate continuation workspace. Use an
absolute path outside EMIR's output directory; ECC passes it unchanged and
does not copy or regenerate it. The PLOC must match the input power grid.
Changing project parameters alone does not update an existing workspace:
select it with `--workspace NAME`, then run `ecc run --workspace NAME --only emir`.

`supply_ground_nets` defaults to `{}`. It maps DEF power-net names to
return-ground **net names** only where Liberty leaves them unspecified; it
neither overrides a known Liberty association nor changes voltages, power, or
DEF connectivity, and resolves only to routing-metal PG ground pins. Nonzero
per-supply current without a known return is rejected. iPW's native V2 TSV
preserves each supply's voltage and power; ECC forwards it without conversion.
iEMIR writes `NN_emir_ecc/report/supply_coverage.rpt` and `supply_gaps.tsv` to
show which rails have analyzed power and ground contacts. An exploratory run
with omitted PLOC domains is not a full-chip power signoff.

Sub-phases are load data → run
EMIR → save data. Native reports under
`NN_emir_ecc/data/emir/emir_reporter/` are copied into `NN_emir_ecc/report/`.
`emir` is an advisory flow step: an incomplete analysis is recorded, but does
not by itself stop the remaining flow.

## 14. harden (ecc-tools)

No step-specific configuration file: it reuses `db_ecc.json` to locate its inputs (the DEF/netlist output by `filler`) and its output (`NN_harden_ecc/output`). Sub-phases are just load data → run harden. Alongside `<design>_harden.gds` and `<design>_harden.lef`, Harden exports max and min Liberty models for every configured signoff scenario under `output/timing_models/`. The TYP/TYPICAL max model remains the default `<design>_harden.lib` (see §13).

Harden does not produce a DEF. Its optional layout view can reuse an upstream snapshot. If none is available, `eager` or active Replay exports a view immediately; `lazy` without Replay leaves the view absent. `flow.skip_display_plots=true` suppresses the thumbnail, including when reusing a snapshot.

## 15. ECC CLI configuration commands by step

Every field is set the same way — `ecc param set KEY VALUE` — so each step below shows only a few representative keys; run the listed `ecc param list --step STEP` for the complete set of tunable fields, defaults, and constraints in the current version. `VALUE` is a value placeholder; lists and objects must be passed as JSON literals, for example `ecc param set cts.routing_layer '[4, 5]'`. Commands write to the project `ecc.toml` by default; to change an existing workspace, append `--workspace NAME` (except for PDK path parameters; see §1.4).

### 15.1 Shared db configuration and PDK paths

The DEF, netlist, and output paths in `db_ecc.json` are generated by step scheduling and cannot be set with the CLI. The following PDK/design resource paths populate their corresponding db fields:

```bash
ecc param list --all --plain   # pdk is a config owner, not a flow step: --step pdk lists nothing
ecc param show pdk.tech
ecc param set pdk.tech VALUE   # likewise pdk.lefs, pdk.libs, pdk.gds, pdk.mapping_file, pdk.sdc, pdk.spef
```

Use `ecc pdk set-root PATH` for `pdk.root`; it is not an `ecc param` field. The first routing layer is set by `route.bottom_layer` in the routing step; see §15.6.

### 15.2 synthesis

Other than target frequency and optional `read_slang` flags, the inputs, outputs, and PDK-derived variables in `global_var.tcl` do not have field-by-field CLI overrides:

```bash
ecc param list --step synthesis
ecc param set design.frequency_mhz VALUE
ecc param set synthesis.slang_args '["--allow-hierarchical-const"]'
```

### 15.3 floorplan

`temp_directory_path` is generated/protected and cannot be set through the CLI. The other reviewed `floorplan_ecc.json` fields are set the same way, for example:

```bash
ecc param list --step pre_floorplan
ecc param set floorplan.core_util VALUE
ecc param set floorplan.die_builder.die_size.width_micron VALUE   # nested fields use dot paths
ecc param set floorplan.phy_placer.well_tap.distance_micron VALUE
```

### 15.4 placement / legalization

Each DreamPlace step resolves its own `<step dir>/config/dreamplace_ecc.json`, so a `place.*` value is set per step (§1.6). `aux_input`, the LEF/DEF/netlist inputs, result directory, and design name are workflow-managed and have no CLI parameters.

```bash
ecc param list --step placement
ecc param set placement:place.target_density VALUE
ecc param set placement:place.num_threads VALUE
```

Legalization takes its own `legalization.*` parameters, which set the same DreamPlace fields as the matching `place.*` parameters but only in the legalization step config; unset, it reads its step default (such as `single_side_cell_padding_flag=1`) or the workspace baseline value. Its forced fields (`run_modes.MODE_FLAGS`) are applied last; `detailed_place_flag` stays off to protect the repaired hold timing and is not settable.

| Parameter | Type / range | Default | Written to (config field) |
|---|---|---|---|
| `legalization.cell_padding_sites` | int [0, 64] (sites) | 1 (sg13g2: 0) | dreamplace `cell_padding_sites` |
| `legalization.single_side_cell_padding_flag` | {0, 1} | 1 | dreamplace `single_side_cell_padding_flag` |
| `legalization.bndry_padding_x` | int ≥ 0 (dbu) | 0 | dreamplace `bndry_padding_x` |
| `legalization.bndry_padding_y` | int ≥ 0 (dbu) | 0 | dreamplace `bndry_padding_y` |
| `legalization.num_threads` | int ≥ 1 | 8 | dreamplace `num_threads` |
| `legalization.deterministic_flag` | {0, 1} | 1 | dreamplace `deterministic_flag` |

```bash
ecc param set legalization:legalization.cell_padding_sites 0
ecc run --set legalization:legalization.num_threads=4
```

These values do not reach timing_optimization's inner legalization.

### 15.5 timing optimization

Sizer has an ECC-owned configuration for its FF/MIN hold-only pass. Its internal DreamPlace legalization resolves its own `<step dir>/config/dreamplace_ecc.json` from the workspace baseline (§1.6, with `cell_padding_sites` defaulted to `0`) and has no settable DreamPlace parameters, and its routing-layer limits use `route.bottom_layer` / `route.top_layer` from §15.6. Sizer inputs, outputs, and generated scripts remain workflow-managed.

```bash
ecc param list --step timing_optimization
ecc param set timing_opt.hold_margin VALUE
ecc param set timing_opt.hold_rc_mode global_routing
```

`timing_opt.hold_margin` maps to `sizer_ecc.json`'s `hold_stage.hold_margin`, is in ns, defaults to `0.1`, and is emitted as `-hold_margin VALUE` in the generated `hold.cmd_file`. `timing_opt.hold_rc_mode` selects the `hold_stage` RC mode; `global_routing` also generates `hold.rc_file` and emits `-setRCFile`.


### 15.6 cts and routing

```bash
ecc param list --step cts
ecc param set cts.max_fanout VALUE
ecc param set cts.skew_bound VALUE
ecc param set cts.routing_layer VALUE
ecc param set cts.buffer_type VALUE

ecc param list --step routing
ecc param set route.bottom_layer VALUE
ecc param set route.top_layer VALUE
ecc param set route.RT.-thread_number VALUE
```

The temporary directory in `routing_ecc.json` is generated by step scheduling and cannot be set through the CLI.

### 15.7 Inserted LEC checks, drc, lvs, post_route_lec, and power_analysis

These steps have no step configuration that `ecc param` can modify: `drc_ecc.json` is empty, LEC steps use the kepler-formal configuration they generate (see §11), LVS follows the tool default flow, and `power_analysis` has no explicit step config (the runner reuses `db_ecc.json` internally). Use these commands to confirm their actual configuration files:

```bash
ecc config lec@synthesis   # an inserted LEC check, by its step name
ecc config drc
ecc config lvs
ecc config post_route_lec
ecc config power_analysis
```

### 15.8 filler

```bash
ecc param list --step filler
ecc param set filler.-min_filler_width VALUE
```

### 15.9 rcx

`output` is a workflow-generated path; the tunable runtime parameter is:

```bash
ecc param list --step rcx
ecc param set rcx.thread_num VALUE
```

### 15.10 sta

`liberty` defaults to the PDK-provided corner list and is rarely changed; when it must be,
`sta.liberty` accepts a JSON literal (corner/temperature/path entries) via `ecc param set`.
The STA JSON signoff corners and runtime maximum path count are configurable:

```bash
ecc param list --step sta
ecc param set sta.signoff VALUE
ecc param set sta.max_paths VALUE
```

### 15.11 harden

harden has no dedicated `ecc param` schema; it only reuses workflow-generated `db_ecc.json` inputs and outputs. Use `ecc config harden` to confirm that the step has no configuration file.

### 15.12 emir

Use the project command for new workspaces or add `--workspace NAME` for an existing one.

```bash
ecc param list --step emir
ecc param set emir.technology_file_path /path/to/process.tech
ecc param set emir.technology_file_path /path/to/process.tech --workspace NAME
```

The technology file is required for runs that include `emir`. The analysis
results remain advisory. See §13.5 for details.

## 16. Configuration inspection and modification cheat sheet

```bash
ecc config pre_floorplan     # list the config files the floorplan stages actually use
ecc config --plain            # project-level config (ecc.toml after resolution)
ecc param list --step cts                 # list all tunable CTS fields
ecc param list --all                      # show the full reviewed schema (--all --plain also lists pdk.*)
ecc param apply --set k=v --unset k2      # atomically apply a batch of parameter edits
ecc param show KEY / diff                 # single parameter / diff against defaults
ecc param set placement:place.target_density 0.55  # change a step-scoped parameter (written to ecc.toml; applies when a workspace is next created)
ecc param set cts.skew_bound 0.05         # set a CTS JSON field directly
ecc param unset placement:place.target_density     # remove the override, back to the default
ecc param set cts.skew_bound 0.06 --workspace default  # change only one workspace (see §1.4)
ecc param diff --workspace default        # that workspace's local overrides and baselines
ecc run --set placement:place.target_density=0.55  # one-off override: applies only to a freshly created (or --overwrite) workspace
```

Recommended practice for making changes: **use `ecc param` (and `ecc macro` for macro placement); use `--step` / `--all` to discover fields; never edit `params.toml` or managed `config/` files directly**. Step configuration derivation can overwrite mapped fields, while a full `ecc workspace refresh` refuses detected changes unless `--force` is supplied.

---

*A `*` mark means the field is driven by a user parameter.*

## 17. Automation boundaries for configuration

This section targets automation agents and batch scripts; it sets the boundaries for changing configuration.

Before tuning parameters, check which fields are actually public — run `ecc param list --all`, `ecc param show`, or the installed version's `--help` — then change them with `ecc param set` or `ecc param unset` in the scope that owns them. As a rule, do not edit `home/params.toml`, generated JSON/Tcl, or internal templates by hand. Use the analysis-only keys `qor.profile` and `qor.power_budget_w` (watts) for [QoR scoring](ecc-qor-ref.en.md). `run --set` only applies when creating a new workspace, and the override must be recorded as part of the candidate's provenance. When changing parameters on an existing workspace, first work out which steps are invalidated and what range must be rerun.

A field mentioned in documentation but absent from the current public schema is not a usable interface. Configure flow policy through the project `ecc.toml` `[flow]` keys (`preset`, optional `start`/`end`, `skip_steps`, `lec_engine`, `insert_steps`, `max_parallel_steps`), not by hand-editing persisted workspace `home/params.toml` or `home/flow.json`; likewise do not hand-write QoR profiles/budgets or unreviewed DreamPlace fields. If the CLI lacks a capability you need, record the version, the command output, and the impact — do not claim the configuration succeeded. Changing frequency, corners, constraints, or verification coverage changes what an experiment means: give it its own candidate and never compare it directly against the original result.
