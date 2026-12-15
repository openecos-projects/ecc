# Staged Floorplan Flow

In workspace paths, `NN` denotes the step index. Read the actual directory name from the matching `steps[].directory` in `home/flow.json`.

The `rtl2gds` preset persists floorplanning as three separate stages within this
surrounding sequence:

```mermaid
flowchart LR
    SYN[Synthesis\nYosys] --> LEC[lec@synthesis\noptional; inserted with insert_steps]
    LEC --> PRE[pre_floorplan\necc]
    PRE --> MACRO[macro_placement\nDreamPlace]
    MACRO --> POST[post_floorplan\necc]
    POST --> PREPLACE[preplace\nSizer]
    PREPLACE --> PLACE[placement\nDreamPlace]
```

A normal `ecc run` executes the stages consecutively. They are separate so
each result, log, and flow state can be inspected or re-run independently.
The split does **not** add an automatic GUI pause protocol.

## Stages

| Persisted step | Tool | Workspace directory | What it does |
| --- | --- | --- | --- |
| `pre_floorplan` | ecc | `NN_pre_floorplan_ecc/` | Marks the clock net when `clock` is set, builds the initial die/core plan, and runs the simple floorplan. It derives `config/floorplan_ecc_simple.json` from the shared configuration and clears `macro_placer.file_path`. |
| `macro_placement` | DreamPlace | `NN_macro_placement_dreamplace/` | Runs macro-only placement from the pre-floorplan database, then writes the Tcl macro-location handoff. Manual `macro.placements` skips DreamPlace and uses the Tcl rendered during configuration refresh. |
| `post_floorplan` | ecc | `NN_post_floorplan_ecc/` | Sets `macro_placer.file_path` in the shared `floorplan_ecc.json` to `macro_location.tcl`, then completes floorplanning: tracks, IO pins, tap/endcap cells, PDN, outputs, and analysis. |

`Floorplan` remains the shared configuration key; it is not an executable flow
step. Use the three persisted names above when selecting steps in an existing
workspace.

## Macro-location handoff

After successful macro-only placement, the flow writes
`config/macro_location.tcl`. Only the current `macro_location.tcl` spelling is supported; older workspaces
must be recreated.

The file is the iDB/Tcl handoff between macro placement and post-floorplan.
Each hard macro is represented by these commands, with coordinates in microns:

```tcl
placeInstance <instance> <x_micron> <y_micron> <orientation>
setInstancePlacementStatus -status fixed -name <instance>
```

`post_floorplan` passes this file to iFP through `floorplan_ecc.json` with
`macro_placer.file_path`. An empty file is valid for a design with no hard
macros. Every listed instance must exist in the design; old four-column
location text files are not valid handoffs. The generated orientation values
are `R0`, `R90`, `R180`, `R270`, `MY`, `MX90`, `MX`, and `MY90`.

Manual macro locations are managed through the `macro.placements` parameter
and the `ecc macro` commands:

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
ecc macro remove u_ram0
ecc macro import /path/to/macro_location.tcl   # adopt an externally supplied handoff
ecc macro show
```

While `macro.placements` is non-empty, the placements are rendered into
`config/macro_location.tcl` whenever the workspace configuration is created or
refreshed, and `macro_placement` keeps its load/save flow but skips DreamPlace
macro placement — `post_floorplan` commits the macros from the file as fixed.
Removing the last entry clears the parameter and restores the automatic
DreamPlace behavior. Hand-editing the file is not supported: without
`macro.placements` set, re-running `macro_placement` regenerates the handoff.

To make hand placement mandatory, set `macro.manual_placement true` before the
run (the Studio Flow Setup card exposes it as **Manual macro placement**). At
`macro_placement`, ECC verifies that both `macro.placements` and the generated
`config/macro_location.tcl` contain placements. If either is missing, the step
stops as incomplete with a message to finish macro placement first; saving the
layout through Chip Viewer or `ecc macro` and rerunning the step resumes the
flow. Leave the flag off for designs that should use automatic DreamPlace
placement.

## Resuming or re-running stages

The normal command resumes from the first non-successful persisted step:

```bash
ecc run --workspace default --resume
```

For an existing workspace, `--from` and `--to` use the persisted snake_case
names. For example:

```bash
# Recreate the initial plan and macro handoff.
ecc run --workspace default --from pre_floorplan --to macro_placement

# Apply an existing or manually supplied Tcl handoff without rerunning macros.
ecc run --workspace default --from post_floorplan --to post_floorplan
```

Re-running a stage replaces that stage's output and marks downstream stages
for re-execution. On a new range workspace, `--from` and `--to` must be used
together and the entry step's required design inputs must already be declared.
See the [CLI User Guide](ecc-user-guide.en.md) for the full selector rules.

## Configuration

All floorplan stages share the workspace's `config/floorplan_ecc.json`.
`pre_floorplan` uses a generated simple copy with `macro_placer.file_path = ""`;
`post_floorplan` uses the shared file with that path set to the macro handoff.
ECC no longer emits `macro_placer.mode` and removes it when refreshing older
configs. iFP still accepts legacy `auto`/`file` values; IO placer modes are unchanged.
Use `ecc param` or `ecc.toml` parameters to change reviewed floorplan settings
rather than relying on generated per-run values. The
[Configuration Reference](ecc-config-ref.en.md) lists the supported floorplan
parameters and JSON fields.

## Automation boundaries

Automation agents and scripts must follow these constraints when changing the floorplan. The three floorplan stages hand off state through the managed `macro_location.tcl`; never edit generated files to change the design. The macro list must cover every hard macro, coordinates are in microns, and orientations must be one of the supported values. For every change to macros, die/core, density, or padding, record where the parameter came from, its units, the workspace, which downstream steps it invalidates, and what range you actually reran. Do not fake routing convergence by lowering utilization or dropping macros.
