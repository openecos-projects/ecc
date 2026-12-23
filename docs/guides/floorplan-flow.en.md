# Staged Floorplan Flow

In workspace paths, `NN` denotes the step index. Read the actual directory name from the matching `steps[].directory` in `home/flow.json`.

The `rtl2gds` preset persists floorplanning as three separate stages within this
surrounding sequence:

```mermaid
flowchart LR
    SYN[Synthesis\nYosys] --> LEC[lec@synthesis\noptional; inserted with insert_steps]
    LEC --> PRE[pre_floorplan\necc]
    PRE --> MACRO[macro_placement\necc]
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
| `macro_placement` | ecc | `NN_macro_placement_ecc/` | Places hard macros in the initial floorplan or preserves the manual Tcl handoff. |
| `post_floorplan` | ecc | `NN_post_floorplan_ecc/` | Reads `macro_location.tcl` through `macro_placer.file_path`, then completes floorplanning: tracks, IO pins, tap/endcap cells, PDN, outputs, and analysis. |

`Floorplan` remains the shared configuration key; it is not an executable flow
step. Use the three persisted names above when selecting steps in an existing
workspace.

## Macro-location handoff

With `lec@synthesis` inserted as shown above, ECC runs `macro_placement` in
`04_macro_placement_ecc/`. The default `macro.engine = "ifp"` runs the native
C++ iFP analytical placer on the CPU. It accounts for design rules (DRC)
and needs neither a GPU nor DreamPlace. To use DreamPlace, set
`macro.engine = "dreamplace"` under `[params]` in `ecc.toml` or run
`ecc param set macro.engine dreamplace --workspace default`. Both engines run under `ecc`.

Both automatic engines write `config/macro_location.tcl`. After an iFP run,
ECC records a digest of this file. For an unchanged iFP handoff, `post_floorplan`
uses dynamic placement halos and sole-layer blockages by default.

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

Set `macro.placements` with Chip Viewer, in `ecc.toml`, or with `ecc macro`.

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
ecc macro remove u_ram0
ecc macro import /path/to/macro_location.tcl   # adopt an externally supplied handoff
ecc macro show
```

While `macro.placements` is non-empty, the placements are rendered into
`config/macro_location.tcl` whenever the workspace configuration is created or
refreshed. `macro_placement` loads and saves the design without running either
automatic engine. `post_floorplan` fixes the macros at the supplied positions
and uses the configured halo and blockage settings. Removing the last entry restores
the configured engine unless manual placement is mandatory. A new automatic
run overwrites any hand edits to the Tcl file.

To make hand placement mandatory, set `macro.manual_placement true` before the
run (the Studio Flow Setup card exposes it as **Manual macro placement**). At
`macro_placement`, ECC verifies that both `macro.placements` and the generated
`config/macro_location.tcl` contain placements. If either is missing, the step
stops as incomplete with a message to finish macro placement first; saving the
layout through Chip Viewer or `ecc macro` and rerunning the step resumes the
flow. Leave the flag off for designs that should use automatic placement.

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
iFP places macros using `data/macro/floorplan_ecc_macro.json` in the step directory
with the same empty path. For a verified iFP handoff, `post_floorplan` points
`floorplan_ecc_post.json` at the Tcl file so runtime protections stay local to
the run. Manual placements use the shared configuration.
ECC no longer emits `macro_placer.mode` and removes it when refreshing older
configs. iFP still accepts legacy `auto`/`file` values; IO placer modes are unchanged.
Use `ecc param` or `ecc.toml` parameters to change reviewed floorplan settings
rather than relying on generated per-run values. The
[Configuration Reference](ecc-config-ref.en.md) lists the supported floorplan
parameters and JSON fields.

## Automation boundaries

Automation agents and scripts must follow these constraints when changing the floorplan. The three floorplan stages hand off state through the managed `macro_location.tcl`; never edit generated files to change the design. The macro list must cover every hard macro, coordinates are in microns, and orientations must be one of the supported values. For every change to macros, die/core, density, or padding, record where the parameter came from, its units, the workspace, which downstream steps it invalidates, and what range you actually reran. Do not fake routing convergence by lowering utilization or dropping macros.
