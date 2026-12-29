# ECC CLI Tutorial: From Zero to RTL → harden with a Signoff Package

This tutorial is for first-time ECC users: starting from a bare Linux machine, install the `ecc` command-line tool and drive a Verilog RTL design ([gcd](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/gcd.v), a greatest-common-divisor unit) through the full **synthesis → placement & routing → physical verification → logic equivalence check (LEC) → timing signoff → harden** flow, ending up with:

- **Harden deliverables**: GDS layout, abstract LEF, and timing LIB;
- A **signoff package** `gcd_signoff_package.tar.gz` (RTL / configs / deliverables / LEC proof / reports);
- **Three reports**: design summary (text), QoR score, and signoff checklist.

The target process is the mainline [ICS55 v2 (9T) PDK](https://github.com/openecos-projects/icsprout55-pdk) (an open-source 55 nm educational PDK). Physical-design numbers from the example gcd run vary with the installed toolchain. The example directory is `~/ecc-demo`.

> The standard ICS55 9T profile covers the gcd flow. Installation time depends on network speed, and runtime depends on the host and the enabled checks.

## The Big Picture

```mermaid
graph LR
    A[Install ecc CLI<br/>+ PDK + Yosys] --> B[ecc init gcd<br/>create project, add RTL]
    B --> C[ecc doctor / check<br/>environment & config checks]
    C --> D[ecc run --preset rtl2gds<br/>22-step flow]
    D --> E[ecc status / log<br/>inspect results & logs]
    E --> F[ecc signoff export<br/>signoff tar.gz]
    E --> G[ecc report summary<br/>design summary]
    E --> H[ecc report qor / checklist<br/>QoR & signoff checklist]
```

## 1. Requirements

| Item | Requirement |
|---|---|
| OS | Linux x86_64 (other architectures are untested) |
| Basic commands | `bash`. Manual setup also uses `sha256sum`, `tar`, `git`, `make`, `curl` and `bzip2`. |
| Disk | Allow at least 6 GiB for a fresh standard installation or 15 GiB for full. Check the plan and allow extra space for workspaces. |
| Network | Access to the signed snapshot provider. Manual setup also uses GitHub for the PDK and OSS CAD Suite. |
| Python / deps | **None**. ecc-tools, DreamPlace, etc. are bundled inside the CLI package |

## 2. Installing the ecc CLI (from zero)

### 2.1 Use a signed 9T snapshot

Use an existing [ecosup](https://github.com/openecos-projects/ecos-installer)
installation on Linux x86_64 (glibc 2.34+, fontconfig, libxcb). Verify the
client release and root keys through an independent trusted channel. Obtain
the signed 9T snapshot's SHA-256 and ECC commit from the release provider.
If the trusted client or a compatible snapshot is unavailable, use the
source build below. Older public bootstrap scripts may install an incompatible PDK.

Review the plan first. The standard backend includes ECC, Yosys, Sizer,
Kepler Formal and the ICS55 v2 (9T) PDK. Five Liberty groups cover the
13 default STA scenarios.

```bash
ecosup --json resolve --profile cli --with-toolchain --pdk-profile standard
```

In the `plan` event, check that `pdk_profile` is `ics55-9t-standard`,
`disk_ok` is `true` and `snapshot_digest` matches the approved SHA-256.
Enter that digest in Bash only after checking it. Use the same channel
and mirror options for `resolve` and `install`. For a private service, use
its `--mirror URL` and pass `--trust-root FILE` on every `ecosup` command
if the service uses separate root keys.

```bash
read -r -p 'Verified snapshot SHA-256> ' digest &&
[[ $digest =~ ^[0-9a-f]{64}$ ]] &&
ecosup install --profile cli --with-toolchain --pdk-profile standard \
  --expected-snapshot "$digest" &&
ecosup doctor --verify-integrity
```

After installation and integrity checks succeed, run these commands outside
any project or workspace so an existing `ecc.toml` cannot override the managed PDK.

```bash
ecosup exec --profile cli -- ecc version --json
ecosup exec --profile cli -- ecc pdk verify --profile standard --json
```

Confirm that `commit` matches the expected ECC commit, `cli_protocol_version`
is 2, `workspace_schema_version` is 3, `pdk_schema` is `ics55-v2` and
`supported_pdk_profiles` includes `ics55-9t-standard`. Continue only if the
PDK check passes. The version number alone cannot identify the PDK schema.

Define this function in the current Bash session so the `ecc` examples use
the verified tools and `ECC_PDK_ROOT`. In a new shell, define it again or
run `ecosup exec --profile cli -- ecc` directly.

```bash
ecc() { ecosup exec --profile cli -- ecc "$@"; }
```

### 2.2 Running from source (optional)

Clone the repository with `--recursive` as the [README](https://github.com/openecos-projects/ecc/blob/main/README.md#build-from-source) describes (`chipcompiler/thirdparty/` pulls in `ecc-tools` and `ecc-dreamplace`), then set up the `uv` workspace per the [development guide](https://github.com/openecos-projects/ecc/blob/main/docs/development.md):

```bash
git clone --recursive https://github.com/openecos-projects/ecc.git
cd ecc
uv sync --no-build-isolation-package ecc-dreamplace --no-build-isolation-package ecc-tools-bin
source .venv/bin/activate
ecc version --json
```

Compare `git rev-parse HEAD` with the `commit` field and check the protocol fields
as in §2.1. If the checkout lacks `ics55-v2` support, stop and switch to a verified
9T revision, then update the submodules and resync the workspace. Keep the
virtual environment active and continue at the PDK setup in §2.3.

### 2.3 Manual install (optional)

Start in a fresh Bash session. If your release provider has verified a
9T build, use its exact tag on the [ECC releases page](https://github.com/openecos-projects/ecc/releases)
to obtain `ecc-cli-linux-x86_64.tar.gz`. Compare the archive's SHA-256
with the trusted release record before extracting into an empty directory.
If no compatible release is available, use the source build.

```bash
sha256sum ecc-cli-linux-x86_64.tar.gz
```

Continue only if the digest matches.

```bash
mkdir -p "$HOME/.local" &&
ecc_dir=$(mktemp -d "$HOME/.local/ecc.XXXXXXXX") &&
tar -xzf ecc-cli-linux-x86_64.tar.gz -C "$ecc_dir" &&
"$ecc_dir/ecc" version --json
```

Keep `ecc` and `_internal/` together. Check the commit and protocol fields above
before using that directory for the current session.

```bash
export PATH="$ecc_dir:$PATH"
```

**Set up the mainline PDK.** Start here if you built ECC from source. The
following commands pin a mainline commit, check `VERSION`, and use `make unzip`
to verify and extract the seven Liberty and GDS archives.

```bash
mkdir -p "$HOME/.local" &&
pdk_dir=$(mktemp -d "$HOME/.local/ics55.XXXXXXXX") &&
git clone --no-checkout https://github.com/openecos-projects/icsprout55-pdk.git "$pdk_dir" &&
git -C "$pdk_dir" checkout --detach 525ac37736bc43223259d853e20314f5bf60fe33 &&
test "$(cat "$pdk_dir/VERSION")" = ics55-v2 &&
make -C "$pdk_dir" unzip &&
export ECC_PDK_ROOT="$pdk_dir" &&
ecc pdk verify --root "$ECC_PDK_ROOT" --pdk ics55 --profile standard --json
```

**Set up the backend tools.** Obtain a Linux x86_64 build with Yosys 0.67
or newer and built-in slang from [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases).
Verify the archive and save it as `oss-cad-suite.tgz`.

```bash
oss_dir=$(mktemp -d "$HOME/.local/oss-cad.XXXXXXXX") &&
tar -xzf oss-cad-suite.tgz -C "$oss_dir" &&
export CHIPCOMPILER_OSS_CAD_DIR="$oss_dir/oss-cad-suite" &&
"$CHIPCOMPILER_OSS_CAD_DIR/bin/yosys" -V
```

The full flow also requires compatible Sizer and Kepler Formal builds.
Follow the [development guide](https://github.com/openecos-projects/ecc/blob/main/docs/development.md)
to configure them and use `ecc doctor` to check the tools.

To save a path for a project, run the following commands in the project root
after completing §3.1.

```bash
ecc pdk set-root "$ECC_PDK_ROOT"   # attach an already-provisioned PDK (written to ecc.toml)
ecc pdk show                     # show the effective PDK root and where it came from
ecc pdk verify --profile standard # check the standard profile and project resources
# To return to environment selection later, run ecc pdk unset
```

### 2.4 Verify the installation

```console
$ ecc version
ecc 0.1.0a12
dreamplace 0.1.0a7
ecc_tools 0.1.0a13
runtime ECC CLI
yosys 0.69+24
sizer 0.1.0-alpha
klayout 0.30.2
```

Then run an environment check (works from any directory; only **required** failures produce a non-zero exit code):

```console
$ ecc doctor
[status]
  doctor: environment
  status: failed             # a missing required component returns rc=1
  checked: 9
  failed: 1
  attention: 0
  run: ecc run
  component: yosys
  status: pass
  required: True
  detail: ~/.local/oss-cad-suite/bin/yosys
  installed_at: 2026-10-21T08:30:55+00:00
  component: yosys-slang
  status: pass
  required: True
  detail: read_slang frontend available
  component: ecc-tools       # dreamplace / kepler-formal / pdk are listed the same way
  ...
  component: sizer
  status: fail
  required: True             # required by doctor and by Timing optimization
  ...
```

`installed_at` is a best-effort UTC timestamp derived from the resolved
install path's filesystem metadata; it is omitted when the path is unavailable.

All required components (yosys, yosys-slang, ecc-tools, dreamplace, sizer, kepler-formal, and pdk; klayout is optional) must `pass` before `ecc doctor` succeeds. kepler-formal runs the equivalence checks: the post-route LEC and the synthesis check inserted in §4.1. A ready Sizer has both its executable and runtime root. The complete `rtl2gds` flow contains Timing optimization; fresh or `--overwrite` `rtl2gds` targets check Sizer during startup preflight and return `env_not_ready` when it is missing. Existing workspaces and `--workspace` reruns skip preflight, so a missing Sizer can still fail mid-flow. For missing components follow `ecc doctor`. For the managed backend, check the toolchain snapshot as in §2.1.

## 3. Creating Your First Project

### 3.1 Initialize

```console
$ mkdir ~/ecc-demo && cd ~/ecc-demo
$ ecc init gcd --example gcd
[init]
  project: gcd
  status: created
  path: gcd
  check: ecc check --project gcd
  run: ecc run --project gcd

$ cd gcd
```

This generates the project skeleton:

```
gcd/
├── ecc.toml                         # project config
├── project.json                     # project identity and workspace registry
├── rtl/gcd.v                        # GCD RTL
└── timing_constraints_template.tcl  # five-field timing input template, see §3.3

# the workspace is created by the first `ecc run`: `gcd/default/` by default and
# registered in `project.json`. Create another managed workspace with
# `ecc run --workspace <name>`. Legacy `runs/<id>/` projects are not migrated; create a new project and workspace.
```

### 3.2 Check the RTL

`--example gcd` writes the bundled 16-bit subtractive GCD example to
`rtl/gcd.v` and sets `design.rtl`. No extra download is required. If you
used `ecc init gcd` without `--example`, supply the source file and register
its path with `ecc project set design.rtl rtl/gcd.v`.

Sources may also stay outside the project: `ecc project set design.rtl /path/to/filelist.f` selects an external filelist without copying it into the project root. Workspace creation snapshots its inputs into `origin/`. See [examples/gcd/README.md](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/README.md#using-filelist) and the [filelist grammar](https://github.com/openecos-projects/ecc/blob/main/docs/specification/filelist-grammar.md).

### 3.3 Understanding ecc.toml

```toml
[design]
name = "gcd"
top = "gcd"              # top module name
rtl = ["rtl/gcd.v"]
clock_port = "clk"
frequency_mhz = 100.0
sdc = "timing_constraints_template.tcl" # edit this file to change clocks
# Optional entry inputs for a non-RTL range:
# netlist = "inputs/gcd.v"
# golden_netlist = "inputs/gcd-golden.v"
# def = "inputs/gcd.def"
# spef = "inputs/gcd.spef"

[pdk]
name = "ics55"           # this tutorial uses mainline ICS55 v2 (9T)
root = ""                # read the directory from the environment

[flow]
# preset: rtl2gds | syn_sta | synthesis_lec
preset = "rtl2gds"       # the complete RTL-to-Harden flow used in this tutorial
```

For the bundled gcd example, the default top `gcd` and timing template's `clk`/100 MHz clock already match. For your own design, set `top` and `rtl` in `ecc.toml` and edit the template's `primary_clocks` commands.

The following commands illustrate switching to your own design. Skip them to keep running the gcd example.

You can edit `ecc.toml` in an editor, or set the same declarations from the command line with the `ecc project` group (writes `ecc.toml`, comments preserved; see [User Guide §8.5](ecc-user-guide.en.md#85-project--workspace--edit-project-declarations-and-refresh-workspaces) (`ecc doc ug`)):

```bash
ecc project set design.top my_chip            # set one declaration
ecc project set design.rtl rtl/cpu.v rtl/uart.v   # replace the whole RTL list
ecc project add design.rtl rtl/sram.v         # append one more RTL source
ecc project remove design.rtl rtl/sram.v      # drop an RTL source
ecc project set design.sdc /path/to/timing_inputs.tcl  # select another five-field input
ecc project set flow.preset syn_sta           # switch preset
ecc project show                              # list what ecc.toml declares
```

Two things worth knowing:

- **Timing inputs**: `ecc init` writes five TOML string fields into `timing_constraints_template.tcl`, with an active `clk`/100 MHz default. Edit that file, not the project TOML. ECC snapshots it and generates executable Tcl under `origin/pre_CTS/` and `origin/post_CTS/`; complete SDC files must be converted first. See [the timing input format](ecc-config-ref.en.md#17-five-user-written-timing-inputs);
- `ecc init` leaves the **PDK root** empty. Projects use `pdk.root` in
  `ecc.toml` first. If empty, ECC uses the first nonempty variable in the
  order `ECC_PDK_ROOT`, `CHIPCOMPILER_ICS55_PDK_ROOT`. The managed environment
  sets `ECC_PDK_ROOT`. Run `ecc pdk show` to check the source. If it reports
  `pdk_root_unavailable`, run `ecc pdk set-root DIR` or set an environment variable.

### 3.4 Validate

```console
$ ecc check
[check]
  project: gcd
  status: checked
  config: ecc.toml
  inspect: ecc status
  run: ecc run
  rtl: pass
    path: rtl/gcd.v
  inspect: ecc check
rc=0
```

`ecc check` validates required config fields and PDK contents (tech LEF / LEF / liberty); RTL source existence is checked by `ecc run` per the entry step when it creates the workspace. **Always check before run** — config mistakes surface here instead of failing the flow halfway through.

## 4. Running the RTL → harden Flow

### 4.1 Start

The `rtl2gds` preset runs all the way through Harden (which produces the GDS + abstract LEF + timing LIB). The post-placement `diff_opt` step is **skipped by default** (`[flow] skip_steps` defaults to `["diff_opt"]`). The synthesis-level equivalence check is not part of the chain: it is an **inserted step**, `lec@synthesis`, which compares the RTL against the synthesized netlist with kepler-formal's sequential equivalence check (SEC). This tutorial keeps `diff_opt` disabled and inserts that check:

```bash
# insert the synthesis check (writes insert_steps = ["lec@synthesis"] to ecc.toml [flow])
ecc flow edit --insert lec@synthesis --yes

# Use the absolute path for your PDK and process corner.
ecc param set emir.technology_file_path /path/to/process.tech
ecc run --preset rtl2gds
```

(The generated `ecc.toml` already selects `rtl2gds`; `--preset` applies to this run only and is not written back.)

In an interactive terminal the CLI renders live per-step progress and log tails; with output redirected to a file it runs silently and prints a summary at the end. With `diff_opt` skipped and `lec@synthesis` inserted, the run has 22 steps:

| # | Step | Tool | What it does |
|---|------|------|--------------|
| 1 | synthesis | yosys | RTL synthesis and technology mapping (slang frontend reads SystemVerilog) |
| 2 | lec@synthesis | kepler_formal | Inserted equivalence check: RTL vs synthesized netlist (SEC) |
| 3 | pre_floorplan | ecc | Mark the configured clock net and build the initial die and core |
| 4 | macro_placement | ecc | Place hard macros with iFP or use manual positions (§6.5). Pass the positions to post_floorplan through Tcl |
| 5 | post_floorplan | ecc | Read the macro-location file; run floorplanning, create tracks, IO pins, tap cells, and PDN |
| 6 | preplace | sizer | Sizer pre-placement preparation |
| 7 | placement | dreamplace | Global placement |
| 8 | diff_sizing | dreamplace | Standalone differentiable cell sizing |
| 9 | cts | ecc | Clock tree synthesis (incl. fanout limits) |
| 10 | legalization | dreamplace | Placement legalization |
| 11 | timing optimization | sizer | Timing optimization (cell sizing) |
| 12 | routing | ecc | Routing |
| 13 | filler | ecc | Filler cell insertion |
| 14 | lvs | ecc | Layout-vs-schematic check |
| 15 | drc | ecc | Design rule check |
| 16 | antenna_check | ecc | Antenna-rule analysis (advisory; does not by itself stop the flow) |
| 17 | post_route_lec | kepler_formal | Logic equivalence check: synthesis netlist vs post-route netlist |
| 18 | rcx | ecc | Parasitic extraction (multi-corner SPEF) |
| 19 | sta | ecc | Multi-corner static timing analysis |
| 20 | power_analysis | ecc | Power analysis using extracted parasitics |
| 21 | emir | ecc | IR-drop and electromigration analysis (advisory) |
| 22 | harden | ecc | Hardened handoff: GDS + abstract LEF + timing LIB |

```mermaid
graph LR
    A[Synthesis<br/>yosys] --> Q[lec@synthesis<br/>kepler_formal, inserted] --> B[Pre Floorplan] --> C[Macro Placement<br/>ecc] --> P[Post Floorplan] --> PP[Preplace<br/>sizer] --> D[Placement<br/>dreamplace]
    D --> DS[Diff Sizing<br/>dreamplace] --> E[CTS] --> F[Legalization<br/>dreamplace] --> T[Timing Opt<br/>sizer] --> G[Routing]
    G --> J[Filler] --> I[LVS] --> H[DRC] --> AN[Antenna Check] --> N[Post-route LEC<br/>kepler_formal] --> K[RCX] --> L[STA] --> W[Power Analysis] --> EM[EMIR] --> M[Harden<br/>GDS/LEF/LIB]
```

For a fresh or `--overwrite` target, `ecc run` preflights components derived from the target flow's actual step-tool mapping: bundled ecc-tools plus preset-selected Yosys, DreamPlace, and Sizer (Sizer only for flows containing Timing optimization, such as `rtl2gds`). kepler-formal is probed when the flow has an LEC step (`post_route_lec` or an inserted `lec@…`). A missing component returns `env_not_ready` with a pointer to `ecc doctor`. Existing workspaces and `--workspace` reruns skip preflight, so a missing Sizer can still fail at Timing optimization.

### 4.2 Watching progress (in a second terminal)

```bash
ecc status                 # overview: run status + per-step status and runtime
ecc log                    # list all log files (with tail previews)
ecc log placement          # print a step's log (ERROR/WARNING lines are highlighted)
```

```console
$ ecc status
[status]
  workspace id: default
  status: ongoing
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

  steps:
    synthesis (yosys) success 0:0:17
      log: ecc log synthesis --workspace default
    lec@synthesis (kepler_formal) success 0:0:1
      log: ecc log lec@synthesis --workspace default
    pre_floorplan (ecc) success 0:0:1
      log: ecc log pre_floorplan --workspace default
    macro_placement (ecc) success 0:0:5
      log: ecc log macro_placement --workspace default
    post_floorplan (ecc) success 0:0:1
      log: ecc log post_floorplan --workspace default
    placement (dreamplace) ongoing 0:0:40
      log: ecc log placement --workspace default
    cts (ecc) unstart
      log: ecc log cts --workspace default
    ...
```

### 4.3 Completion

When the run finishes (reference machine for this article: total flow time **4 min 23 s**, peak memory ~1.5 GB, dominated by DreamPlace placement and multi-corner STA):

```console
$ ecc status
[status]
  workspace id: default
  status: success
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

  steps:
    synthesis (yosys) success 0:0:17
      log: ecc log synthesis --workspace default
    lec@synthesis (kepler_formal) success 0:0:1
    pre_floorplan (ecc) success 0:0:1
    macro_placement (ecc) success 0:0:5
    post_floorplan (ecc) success 0:0:1
    placement (dreamplace) success 0:0:47
    cts (ecc) success 0:0:19
    legalization (dreamplace) success 0:0:1
    timing_optimization (sizer) success 0:0:4
    routing (ecc) success 0:0:6
    filler (ecc) success 0:0:2
    rcx (ecc) success 0:0:0
    sta (ecc) success 0:2:35
    lvs (ecc) success 0:0:1
    post_route_lec (kepler_formal) success 0:0:1
    drc (ecc) success 0:0:2
    harden (ecc) success 0:0:11
rc=0
```

The end-of-run summary points you to the next commands the same way (excerpt from the real output):

```console
$ ecc run --preset rtl2gds
[workspace]
  workspace id: default
  status: success
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default
```

If a step fails, `status` shows `failed`; locate the cause with `ecc log <step>` — remedies in §6–§8. Running `ecc run` again is a no-op when every step has already succeeded; after an interruption or a failure it automatically resumes from the first non-successful step — steps that already succeeded are not rerun.

### 4.4 Where everything lands

Each managed workspace is isolated under `gcd/<workspace-name>/`; `project.json` records it before creation, and each workspace keeps its copied declared inputs in `origin/`. There is no per-workspace project input manifest. Each step has one subdirectory:

```
default/
├── home/               # flow.json (step states) + params.toml + checklist.json
├── origin/             # frozen RTL + timing inputs; pre_CTS/ and post_CTS/ scripts
├── config/             # configs actually in effect per step (view: ecc config <step>)
├── 01_synthesis_yosys/    # each step dir is organized into log/ script/ output/ report/ ...
├── 02_lec@synthesis_kepler_formal/   # inserted RTL-vs-netlist SEC check
├── 03_pre_floorplan_ecc/
├── 04_macro_placement_ecc/
├── 05_post_floorplan_ecc/
├── ...
├── 17_post_route_lec_kepler_formal/   # LEC equivalence check (output/<design>_post_route_lec_result.json)
├── 22_harden_ecc/
│   └── output/
│       ├── gcd_harden.gds     # final layout
│       ├── gcd_harden.lef     # abstract LEF (routing blockage for chip-level integration)
│       └── gcd_harden.lib     # timing LIB (for STA at the integration level)
├── log/                # global log
└── signoff/            # reports from §5 land here
```

Harden deliverables (real artifacts):

```console
$ ls -la default/22_harden_ecc/output/
gcd_harden.gds    7.3 KB   # GDSII layout
gcd_harden.lef     14 KB   # abstract LEF
gcd_harden.lib    7.7 KB   # timing LIB
```

## 5. Producing the Signoff Package and Reports

Once every step reports Success, finish with the `signoff` / `report` command groups.

The commands below run from the `gcd/` project directory, so they need no selector. From another directory, select the project and managed workspace name:

```bash
ecc signoff inspect --project /path/to/gcd --workspace default
ecc signoff export --project /path/to/gcd --workspace default -o /path/to/gcd_signoff_package.tar.gz
```

### 5.1 Check signoff readiness: ecc signoff inspect

First refresh completed-step analysis and inspect deliverable completeness (even `blocked` returns rc=0 — the real gate is at export):

```console
$ ecc signoff inspect
[signoff]
  status    : attention
  workspace : default
  export    : ecc signoff export -o <path>
  report    : ecc report summary

  groups:
    initial        ready      (2/2)     # original RTL + SDC
    config         ready      (3/3)     # required db / rcx / sta configs
    harden         ready      (3/3)     # GDS / LEF / LIB
    final_design   ready      (10/10)   # final DEF/GDS/netlist + per-step reports
    sta            ready      (6/6)     # multi-corner timing reports
    spef           ready      (4/4)     # parasitic files
    reports        attention  (4/6)

  risks:
    [warning] Reports signoff attention
              Advisory analysis completed; review its report and coverage. Execution success is not a signoff verdict.
```

The remaining `attention` comes from warn-policy items. The advisory `antenna_check` and `emir` steps always report attention, even after a successful run, because finishing an analysis is not a signoff verdict: review their reports. An optional package file that is missing shows up the same way. Warn-policy items do not block export; only `blocked` (a missing or failed *required* item) gets rejected at export time. The package still collects every file under `config/`, while only `db_ecc.json`, `rcx_ecc.json`, and `sta_ecc.json` are required for export.

### 5.2 Export the signoff package: ecc signoff export

```console
$ ecc signoff export -o gcd_signoff_package.tar.gz
[status]
  signoff: export
  status: exported
  path: /home/user/ecc-demo/gcd/gcd_signoff_package.tar.gz
  inspect: ecc signoff inspect
rc=0
```

The exact file count varies with generated reports. The package is grouped by handoff logic:

```
gcd_signoff_package/
├── README.md / manifest.json / summary.json   # package readme & manifests
├── initial/          # design inputs: gcd.v, gcd.sdc, params.toml
├── config/           # all step configs (11 JSON files + macro_location.tcl)
├── harden/           # Harden deliverables: gcd.gds / gcd.lef / gcd.lib
├── synthesis/        # intermediate handoffs such as the mapped netlist
└── final/
    ├── design/       # final DEF, GDS, netlist, layout snapshot
    ├── timing/       # per-corner STA reports + spef/ (multi-corner parasitics)
    └── reports/      # per-step QoR metrics + lec@synthesis/ and post_route_lec/ proofs
```

### 5.3 Design summary report: ecc report summary

Same source as the GUI's "export text report", with 8 sections (physical & area / timing closure / clock tree / multi-corner / routing / power / physical verification / execution cost):

```console
$ ecc report summary
[status]
  report: summary
  status: written
  path: /home/user/ecc-demo/gcd/default/signoff/gcd_design_summary.txt
  design: gcd
  bytes: 5894
  view: cat default/signoff/gcd_design_summary.txt
```

The gcd excerpt below shows the 13 default final STA scenarios for `ics55-v2`. Use `cat` on the file above to view your own report.

```
[ 1. PHYSICAL & AREA METRICS ]
  Die Area                2342.40 um² (0.0023 mm²)
  Core Utilization        40 %
  Total Instances         457                  Cells placed

[ 2. TIMING CLOSURE & PERFORMANCE ]
  Target Clock Period     10 ns                Target freq: 100 MHz
  Achieved Fmax           562 MHz              Max operating frequency
  Setup Slack (WNS / TNS) 8.22 ns / 0 ns       TIMING MET
  Hold Slack (WNS / TNS)  0.11 ns / 0 ns       TIMING MET

[ 4. MULTI-CORNER TIMING ]
  Corner                     Setup WNS   Setup TNS    Hold WNS    Hold TNS  Status
  MAX_125/Cworst               8.22 ns        0 ns     0.34 ns        0 ns  PASS
  ...(13 corners in total, all PASS)

[ 7. PHYSICAL VERIFICATION ]
  DRC Status               CLEAN (0 violations)  PASS
  LVS Status               MATCHED (Clean)       PASS

[ 8. FLOW EXECUTION COST ]
  Total Runtime            4m 23s
  Peak Memory Usage        1501.14 MB
```

> The report does not require the flow to be complete — it summarizes whatever has run so far; metrics without data show `—`.

### 5.4 QoR score: ecc report qor

Runs ECC-QoR V5, which reports five quality coordinates (`timing`, `interconnect`, `area`, `power`, `robustness`), blocking and advisory feasibility gates, and evidence completeness. The scalar score combines 80% of the profile-weighted mean over evaluated dimensions with 20% of the lowest evaluated score, so the absence of both a power budget and a baseline leaves `power` unknown without depressing the other dimensions. Any failed blocking gate forces score 0 / `FAIL`; unexecuted or corrupt gate evidence produces `NOT_RATED`. Illustrative abridged output:

```console
$ ecc report qor
[status]
  report: qor
  path: default/signoff/gcd_qor_report.txt
  bytes: ...
  view: cat default/signoff/gcd_qor_report.txt
  design: gcd
  overall score: 98.0
  qor status: GREEN
  gate status: PASS
  dimensions: [{'dimension': 'timing', 'score': 100.0, 'state': 'OPPORTUNITY', 'features': ...},
               {'dimension': 'interconnect', 'score': 100.0, 'state': 'PASS', 'features': ...},
               {'dimension': 'area', 'score': 100.0, 'state': 'PASS', 'features': ...},
               {'dimension': 'power', 'score': None, 'state': 'UNKNOWN', 'features': ...},
               {'dimension': 'robustness', 'score': 94.1, 'state': 'PASS', 'features': ...}]
  status: written
```

How to read this:

- `gate status: PASS` means all applicable blocking gates passed; a high quality score can never hide DRC, LVS, timing, or missing Harden-deliverable failures;
- `power: UNKNOWN` means power measurements or a valid budget/baseline are missing. Its balanced-profile weight is redistributed over the evaluated dimensions rather than counted as zero;
- The report file adds the evidence index, five-dimension notes, deterministic diagnoses, and prioritized intervention hypotheses. See the [QoR Reference](ecc-qor-ref.en.md) for the full formulas and JSON contract.

### 5.5 Signoff checklist: ecc report checklist

Renders `home/checklist.json` (the v3 signoff checklist) into a status report focused on **BLOCKED items**:

```console
$ ecc report checklist
[status]
  report: checklist
  path: default/signoff/checklist_report.txt
  bytes: 3334
  checklist status: attention
  items: 58
  blocked: 0
  attention: 3
  summary counts: {'passed': 55, 'blocked': 0, 'attention': 3, 'unavailable': 0}
  status: written
```

All required checklist items PASS (mapped netlist, the DEF and netlist each design-building step hands on, DRC clean, LVS clean, **LEC equivalence proven**, SPEF integrity, setup/hold closure, Harden GDS/LEF/LIB, ...). The ATTENTION items are warn-policy entries: the advisory `antenna_check` and `emir` steps, which always ask for a report review, and any optional package file that is missing. They never block export.

### 5.6 Open a step GDS in KLayout (optional): ecc gdsview

Some flow steps publish a GDS file under their `output` directory. Open the
single GDS produced by a selected step in KLayout's interactive viewer:

```bash
ecc gdsview --workspace default --step harden
```

The command opens the GDS and keeps the KLayout window open until it is closed;
it does not save a PNG. A step without a GDS is reported clearly, and the
diagnostic lists other workspace steps that do publish GDS files. If a step
contains more than one GDS candidate, remove the ambiguity before retrying.

### 5.7 Open the native layout viewer (optional): ecc chipview

ECOS Studio stores the interactive layout snapshot under selected completed
steps' `output/geometry` directories. Harden is not in that geometry-snapshot
set, so use an earlier physical step such as `filler`. To open its snapshot in
the same native Chip Viewer used by the ECOS Studio layout thumbnail, run the
command from the ECOS Studio AppImage's built-in terminal:

```bash
ecc chipview --workspace default --step filler
```

The command reads `13_filler_ecc/output/geometry/geometry.manifest` and its
sidecar files. It does not read the filler GDS and does not create a PNG. The
AppImage terminal supplies `ECOS_CHIP_VIEWER_BIN`, pointing to the packaged
`chip-viewer-native`; when using a development checkout, set that variable to
an executable Viewer path explicitly. A missing step snapshot, Viewer, or Linux
display produces an actionable error instead of silently switching to
the GDS viewer command. Viewer logs are written to
`default/.chip-viewer/logs/`.

## 6. Tuning Parameters and Rerunning

Getting through once is only the start — the daily backend loop is "tweak → rerun → compare".

### 6.1 Viewing and changing parameters

```bash
ecc param list                          # concise list: legacy parameters and explicit overrides
ecc param list --step cts               # all reviewed CTS fields
ecc param list --all                    # complete schema for every step
ecc param show placement:place.target_density  # one parameter: value/default/range/tool mapping (DreamPlace parameters are set per step: <step>:<param>)
ecc param diff                          # only those differing from defaults
ecc param set placement:place.target_density 0.55 # written to ecc.toml (comments & formatting preserved)
ecc param set cts.skew_bound 0.05       # change a direct CTS configuration field
ecc param set cts.routing_layer '[4, 5]' # lists use JSON literals
ecc param unset placement:place.target_density    # back to default
# Workspace-local overrides — same commands with --workspace; ecc.toml is NOT touched:
ecc param set placement:place.target_density 0.60 --workspace exp1   # writes home/params.toml of exp1
ecc param diff --workspace exp1                            # vs. the values exp1 was created with
ecc param unset placement:place.target_density --workspace exp1      # restore exp1's original value
```

Frequently used legacy parameters are `design.frequency_mhz`, `floorplan.core_util`, `place.target_density`, `route.top_layer`, and `sta.max_paths`. Other static tool fields are supplied by per-step schemas; find them with `--step` or `--all`. Workspace input, output, temporary, and generated paths cannot be changed. PDK path parameters use `ecc param set KEY VALUE`: `pdk.tech`, `pdk.lefs`, `pdk.libs`, and `pdk.mapping_file` resolve against `pdk.root`, while `pdk.sdc`/`pdk.spef` are design data resolved against the project directory; keep `pdk.root` on `ecc pdk set-root`. See [User Guide §9](ecc-user-guide.en.md#9-param--parameter-management) (`ecc doc ug`) for the full contract.

A `--workspace` override marks the parameter's owning step (and everything after it) as pending, so the next `ecc run --workspace exp1` re-runs just that suffix — cheaper than an `--overwrite` rebuild when you only want to tweak one knob. It only works for reviewed parameters (`ecc param list --all`) whose owning step exists in that workspace's flow.

### 6.2 Creating a managed workspace

Name a workspace when creating it; it is automatically registered in `project.json`:

```bash
ecc run --workspace exp1 --preset rtl2gds --set placement:place.target_density=0.55
ecc status --workspace exp1
ecc report qor --workspace exp1
```

`--set KEY=VALUE` applies to that workspace creation only (recorded in its provenance) and does not modify `ecc.toml`. Once `project.json` exists, project-scoped inspection, signoff, and report commands select declared workspaces; specify `--workspace NAME` when more than one is active.

### 6.3 Rerunning

Four rerun scenarios come up all the time in backend iteration (the examples all target the `default` workspace):

**① Resume after an interruption** (the most common): continue from the first non-successful step; steps that already succeeded are reused as-is, never rerun.

```bash
ecc run --workspace default --resume
# A bare `ecc run --workspace default` (no --resume) behaves the same:
# all steps succeeded → no_op; failed/unstarted steps remain → automatically resume from where it stopped
```

**② Full rebuild after a parameter change**: `--set` applies only when a workspace is created; to change parameters on an existing workspace, rerun it with `--overwrite` (or simply create a new workspace for comparison, see §6.2). Cheaper still, the `--workspace`-scoped `param set` from §6.1 invalidates only the affected suffix.

```bash
ecc run --workspace default --overwrite            # rebuild default (with safety checks; deletes only the actual ECC workspace directory)
ecc run --workspace default --overwrite --set placement:place.target_density=0.55
```

The same `--overwrite` rerun is also how an existing workspace picks up changes to its **entry inputs, PDK paths, or `flow.preset`** — those alter the workspace's input snapshot or flow structure. To rebuild the workspace from the current `ecc.toml` *without* running it, use the dedicated command (handy before a batch of runs). Like every fresh workspace target, refresh still runs the startup tool preflight for the selected range, so the flow's tools must be installed first:

```bash
ecc workspace refresh default                      # rebuild inputs/config from ecc.toml, do not run
ecc run --workspace default                        # then run when ready
```

Refresh compares the managed JSON configs and `macro_location.tcl` with `home/config-derived-manifest.json`. If any changed after the last derivation, it returns `derived_configs_modified` without replacing the workspace. Carry the intended change through `ecc param`/`ecc macro`/`ecc.toml`, or use `ecc workspace refresh default --force` only when discarding it is deliberate. Older workspaces without a manifest have no comparison baseline, so their first refresh proceeds.

**③ Rerun a range or a single step in place** (when debugging a step's tool behavior): the rerun steps' `output/` is replaced, and their downstream steps are marked for rerun (outputs kept).

```bash
ecc run --workspace default --from cts --to routing  # rerun the cts→routing range (both ends inclusive)
ecc run --workspace default --from cts             # rerun everything from CTS on
ecc run --workspace default --only placement           # run just the place step (no_op if it already succeeded)
ecc run --workspace default --only placement --force   # rerun this step even if it already succeeded
```

**④ Create a new range workspace from a mid-flow step** (when you already have a netlist/DEF at hand): creation requires both `--from` and `--to`, and the step names at both ends may then be written with lowercase aliases too (e.g. `cts`, `routing`):

```bash
ecc run --workspace cts-only --from cts --to cts     # a workspace that runs only the CTS step
ecc run --workspace pnr --from prefloorplan --to routing  # pre-floorplan through routing
```

**Complete example: reuse existing post-floorplan outputs.** To create a placement-through-routing workspace from the post-floorplan output of existing workspace `2`, do not pass the DEF directly to `ecc run`. The placement entry requires matching `design.def` and `design.netlist`; write those project declarations first, then create the new range:

```bash
PROJECT=~/projects/benchmark/gcd
STEP_DIR=$(python3 -c 'import json,sys; print(next(s["directory"] for s in json.load(sys.stdin)["steps"] if s["name"] == "post_floorplan"))' < "$PROJECT/2/home/flow.json")
SOURCE="$PROJECT/2/$STEP_DIR/output"

ecc project set design.def "$SOURCE/gcd_post_floorplan.def.gz" --project "$PROJECT"
ecc project set design.netlist "$SOURCE/gcd_post_floorplan.v.gz" --project "$PROJECT"
ecc run --project "$PROJECT" --workspace floorplan-2-place-route \
  --from placement --to routing
```

This copies the DEF/netlist into the new workspace's `origin/`, runs placement through routing, and does not rerun post-floorplan; `placement` and `routing` are accepted aliases when creating a range. `ecc project set` changes project-level `ecc.toml`, which also affects later fresh workspaces. If the two fields were previously unset, restore the original project entry after creation with `ecc project unset design.def --project "$PROJECT"` and `ecc project unset design.netlist --project "$PROJECT"`.

The declared entry files are validated against the first step's requirements: `rtl` for Synthesis; `netlist` plus `golden_netlist` for post_route_lec; `netlist` for pre_floorplan; `def` plus `netlist` for macro_placement, post_floorplan, preplace, place, diff_sizing, CTS, legalization, timing optimization, route, filler, RCX, DRC, LVS, and Harden; and `def`, `netlist`, plus `spef` for STA. `sdc` is optional. `antenna_check` and `emir` require `def` and `netlist`. EMIR also consumes upstream grid and power data. `power_analysis` requires `def`, `netlist`, and `spef`. Anything missing fails with a clear error:

```console
$ ecc run --from cts --to routing
[error]
  step_input_missing step_input_missing: cts requires design.def
  step_input_missing step_input_missing: cts requires design.netlist
rc=1
```

> **How to spell step names**: `ecc status`/`ecc log` show lowercase display names (e.g. `placement`, `timing_optimization`). On an existing workspace, `--from`/`--only`/`--to` require the exact persisted names from `home/flow.json` (e.g. `placement`, `cts`, `timing_optimization`); lowercase aliases such as `placement` and `routing` are normalized only while creating a fresh range with both `--from` and `--to`. A mismatch fails with `unknown_step` and lists the names valid for that operation, so copy one as printed:
>
> ```console
> $ ecc run --workspace default --only placemen   # typo: not a persisted step name
> [error]
>   unknown_step unknown step 'placemen'; available steps: Synthesis, lec@synthesis, pre_floorplan,
>   macro_placement, post_floorplan, preplace, place, diff_sizing, CTS, legalization,
>   Timing optimization, route, filler, lvs, drc, antenna_check, post_route_lec, RCX, sta,
>   power_analysis, emir, Harden
> ```

### 6.4 Inspecting a step's effective configuration

```bash
ecc config placement    # config files actually used by that step under the workspace's config/
ecc config --plain      # project-level config (key=value + resolved absolute paths)
```

### 6.5 Placing macros manually (designs with hard macros)

GCD has no hard macros. For designs with SRAMs or analog blocks, step 4 runs the native C++ iFP analytical placer on the CPU by default. It accounts for design rules (DRC) and needs neither a GPU nor DreamPlace. To use DreamPlace, set `macro.engine = "dreamplace"` under `[params]` in `ecc.toml`. Both engines write `config/macro_location.tcl`.

To pin an SRAM array along the datapath, set `macro.placements` in Chip Viewer, `ecc.toml`, or with the commands below. A non-empty list bypasses automatic placement. `post_floorplan` uses the configured halo and blockage settings.

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0    # add/update one macro position (µm, upsert)
ecc macro set u_ram1 --x 150 --y 20.5 --orient MY   # orientations: R0/R90/R180/R270/MX/MY/MX90/MY90
ecc macro show                                      # list the placements and the generated Tcl path
ecc macro remove u_ram0                             # remove one entry
```

Pick the scope that matches your intent:

- **Fix positions before running** (project scope): run `ecc macro set ...` without a selector — it writes `ecc.toml`'s `[params.macro]`, and every workspace created afterwards (`ecc run` / `--overwrite` / `ecc workspace refresh`) renders `config/macro_location.tcl` from it;
- **Adjust an existing workspace**: add `--workspace default` — the Tcl is regenerated immediately and `macro_placement` and its suffix are marked pending. The following `ecc run --workspace default` resumes from `macro_placement`: automatic macro placement is skipped, `post_floorplan` commits the macros `fixed` from the file, and everything from place onwards re-runs.

```bash
ecc macro set u_ram0 --x 120.0 --y 80.0 --orient MY --workspace default
ecc run --workspace default
```

The list must cover **every** hard macro in the design and use real instance names, otherwise `post_floorplan` fails with the missing instance names. See [User Guide §9.5](ecc-user-guide.en.md#95-macro--manual-macro-placement) for the command details and [floorplan-flow.en.md](floorplan-flow.en.md) for the staged floorplan and the handoff format.

## 7. Tuning PPA in Practice

PPA stands for **P**erformance (timing), **P**ower, and **A**rea. Physical-design optimization is a trade-off between the three: raising the target frequency usually costs area and power; raising utilization shrinks the die but worsens routing congestion. This section gives a loop you can copy verbatim: **freeze a baseline → change one parameter at a time → run it in a fresh workspace → compare with QoR reports and snapshots → keep or discard**.

### 7.1 Step one: freeze the baseline

Record the current state before optimizing anything. The `default` workspace from §4 is the baseline:

```bash
mkdir -p comparisons
ecc report qor      # current score and five dimensions (timing/interconnect/area/power/robustness)
ecc report summary  # text summary: area / timing / power sections
ecc report snapshot --workspace default -o comparisons/before.json   # freeze the comparison baseline
```

A snapshot is a read-only copy of `home/engineering-snapshot.json` holding the committed run facts; save one per side of a comparison (see [User Guide §12.5](ecc-user-guide.en.md) — prefer saving while the workspace is idle).

### 7.2 Knob cheat sheet: what to change for which goal

Common parameters mapped to PPA dimensions (defaults in parentheses; the complete registry is `ecc param list --all`, and `ecc param show KEY` prints one parameter's type, range, and write target):

| Goal | Start with these knobs | Trade-off |
|---|---|---|
| Timing (P) | `design.frequency_mhz` (100.0) target frequency; clock tree `cts.max_fanout` (32), `cts.skew_bound` (0.08 ns), `cts.max_buf_tran` (0.5 ns), `cts.routing_layer` ([4,5]); `route.top_layer` (MET5 — higher metals have lower RC) | Higher frequency → more synthesis and timing pressure, usually worse area/power; tighter clock-tree constraints → more buffers, higher insertion delay and power |
| Area (A) | `floorplan.core_util` (0.4) core utilization; `floorplan.aspect_ratio` (1.0) and `floorplan.core_margin` ([2,2] µm); `place.target_density` (0.4) placement density | Higher utilization/density → smaller die but more congestion and timing/DRC risk |
| Power (W) | No dedicated knob; driven indirectly by target frequency and clock structure: `design.frequency_mhz`, the `cts.*` buffer policy | To have QoR score power, set `ecc param set qor.power_budget_w 0.5 --workspace NAME` in watts (see [QoR Reference §8](ecc-qor-ref.en.md)) |
| Routability | `place.cell_padding_sites` (1, site widths), `place.routability_opt_flag` (1), `route.top_layer` (more layers available higher up) | More padding → easier routing, larger area |

Out-of-range values are rejected with `invalid_value` and nothing is written — so experiment freely.

### 7.3 The standard loop: change one knob → fresh workspace → compare

Example goal: **shrink area** — raise utilization and placement density, keep everything else unchanged:

```bash
# 1. Fresh experiment workspace: --set is recorded for this creation only —
#    ecc.toml and default are untouched
ecc run --workspace exp-area --preset rtl2gds \
  --set floorplan.core_util=0.6 --set placement:place.target_density=0.45

# 2. Look at both workspaces' QoR
ecc report qor --workspace default
ecc report qor --workspace exp-area --compare default

# 3. Numeric comparison: save the experiment snapshot, diff against 7.1's baseline
ecc report snapshot --workspace exp-area -o comparisons/after-area.json
ecc compare run --baseline comparisons/before.json --current comparisons/after-area.json
```

`compare run` reports per-metric before/after values, deltas, and trends (output skeleton below; numbers come from your runs):

```console
$ ecc compare run --baseline comparisons/before.json --current comparisons/after-area.json
[run_comparison]
  overall : ...
  counts  : improved=... regressed=... unchanged=... unknown=...
  ...     # steps / metrics / qor / parameter_changes expand section by section
```

How to read it:

- Only metrics whose direction is defined in the registry get improved/regressed (area-like metrics: smaller is better; slack-like metrics: larger is better); unknown directions get a delta only;
- `overall` summarizes numeric-metric and QoR-score trends only — **it is not a signoff verdict**. If area improves but DRC goes from 0 to non-zero, that is a regression; signoff status always comes from `ecc signoff check`;
- When only part of the flow was rerun, some metrics are unknown — that is honest reporting, not an error.

Keeping the winner: keep using `--workspace exp-area`, or make it the project comparison baseline (`ecc project baseline exp-area` — later QoR comparisons use it). Discard failures with `ecc workspace delete exp-area`.

### 7.4 The cheap path on an existing workspace: local parameters + resume

When a full rebuild is not warranted, use a workspace-local override — only the owning step and its suffix are invalidated:

```bash
ecc param set placement:place.target_density 0.50 --workspace exp-area   # invalidates placement and its suffix only
ecc run --workspace exp-area                                    # resumes from placement
ecc param diff --workspace exp-area                             # current overrides vs creation-time values
ecc param unset placement:place.target_density --workspace exp-area      # restore the original value
```

The invalidation scope follows the parameter (`param set` prints `invalidated_steps`): a step-scoped parameter such as `placement:place.target_density` invalidates from the step in its key onward (cheap — only the back half of the physical flow reruns); a workspace-wide parameter invalidates from the earliest flow step that reads any of its target configs (`route.bottom_layer` also writes the floorplan db config, so it invalidates from pre_floorplan; iFP reads `route.top_layer` for macro protection, so it invalidates from macro_placement in this flow); `design.frequency_mhz` invalidates from Synthesis onward (the whole chain — for frequency changes prefer a fresh workspace).

### 7.5 Finding the next knob from the QoR report

The text report generated by `ecc report qor` (`<workspace>/signoff/<design>_qor_report.txt`) contains, beyond the score, **deterministic diagnoses and prioritized intervention hypotheses** — when unsure what to try next, read it first:

- For setup violations, review `design.frequency_mhz`, `cts.skew_bound` and the paths that failed.
- Low `area` dimension → `floorplan.core_util`, `place.target_density`;
- For congestion or DRC problems, inspect hotspots, routed layer-assignment overflow and the independent DRC total. A single DRC violation or early warning alone cannot justify expanding area.
- Per-step detail: `ecc report step placement --section analysis` (all metrics of that step), `ecc report step drc --section analysis` (DRC count and quality gates).

Scoring profiles (`balanced` / `timing_critical` / `low_power` / `area_optimized`), formulas, and the JSON contract are in the [QoR Reference](ecc-qor-ref.en.md).

Check native support and the earliest affected step with `ecc param show KEY --json`. See [project tuning](project-tuning.en.md) to plan the next experiment using completed workspaces. Run `ecc report tuning` to compare measured PPA and inspect step time and memory. Its `--set` option only previews affected steps and costs.

### 7.6 Batch exploration: sweep (advanced)

To try several values of one parameter in one go, use sweep — it builds an isolated workspace per candidate and never touches the baseline:

```bash
ecc sweep create --name density --param placement:place.target_density=0.30,0.45,0.60
ecc sweep run --name density            # runs candidates in order, resumable; --max-candidates N smokes the first N
ecc sweep compare --name density        # table of all candidates
ecc explore rank --name density         # passed-first, descending-QoR ranking
```

Plan/results schemas, ranking, and promotion rules are in [User Guide §11.5](ecc-user-guide.en.md) and the [Sweep Reference](ecc-sweep-ref.en.md).

### 7.7 Beginner pitfalls

- **Change one parameter at a time** — otherwise the comparison cannot be attributed; leave multi-parameter exploration to sweep (§7.6);
- `ecc run --set` only takes effect when **creating** a workspace (`set_requires_fresh_run` is exactly that); for an existing workspace use `ecc param set ... --workspace` or `--overwrite`;
- PPA is a trade-off — one metric improving does not mean the design improved: judge with `ecc report qor` plus `ecc signoff check`;
- Never hand-edit generated files inside a workspace (`config/*.json`, `macro_location.tcl`) — reruns overwrite them or trigger `derived_configs_modified`; make every change through `ecc param` / `ecc macro` / `ecc.toml`.

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ecc: command not found` | No command in the current shell | Use `ecosup exec --profile cli -- ecc version --json` or define the Bash function from §2.1 again |
| `[error] env_not_ready` (at run) | Required tool missing | Run `ecc doctor` and check the managed snapshot in §2.1 or the manual setup in §2.3 |
| `[error] run_exists` | the workspace directory already exists but is not a valid ECC workspace | `ecc run --overwrite`, or select a different `--workspace NAME`. Note: **running `ecc run` again after the flow completed does NOT raise this error** — it no-ops when everything succeeded, and auto-resumes after an interruption |
| `[error] workspace_required` | the project has multiple active workspaces and none was specified | pass `--workspace NAME` with one of the names listed in the error |
| `[error] unknown_step` | an existing-workspace selector does not exactly match a persisted name, or a fresh-range boundary matches neither a persisted name nor an alias | copy one of the available step names listed in the error; see the "How to spell step names" note in §6.3 |
| `[error] set_requires_fresh_run` | `--set` used on an existing workspace | `--set` applies only at creation; use `--overwrite` or a new `--workspace` instead |
| `[error] derived_configs_modified` | `workspace refresh` found a managed JSON config or `macro_location.tcl` changed since the last derivation | preserve the change through `ecc param`/`ecc macro`/`ecc.toml`, or rerun refresh with `--force` to discard it |
| run summary carries `warning: ecc.toml values override different project.json base values` (`config_layer_diverged`) | `ecc.toml` effectively disagrees with the baseline the first run recorded in `project.json`: `pdk.root` resolves to a different PDK than the first run used (e.g. the env var was repointed), or `flow.preset` differs from the workspace's declared range (e.g. a workspace created with `--preset synthesis_lec` under an `rtl2gds` ecc.toml) | does not affect the run result — safe to ignore; aligning the two sides makes it go away (`ecc pdk set-root`, or fix `flow.preset`) |
| `[error] signoff_incomplete` (at export) | required deliverables missing (e.g. a failed step) | `ecc signoff inspect` for blocked items; debug with `ecc status`/`ecc log`, then rerun |
| `ecc check` reports `pdk.root is required` | no PDK found | `ecc pdk set-root <path>` or set `ECC_PDK_ROOT` |
| Missing PDK Liberty | Incomplete 9T installation | Confirm the path with `ecc pdk show`. For the signed snapshot use `ecosup pdk add standard`. For a PDK checkout repeat the extraction in §2.3. |
| Downloads time out | Restricted network | Resolve again using a trusted mirror and check the digest before installing, or use §2.3. |
| doctor shows `sizer: fail` | required Sizer component not installed | `ecc doctor` exits non-zero. The complete `rtl2gds` chain contains Timing optimization, so install Sizer before running it. Build ecc-sizer per the remediation hint |
| synthesis log says `yosys slang frontend check failed` | yosys lacks the slang frontend | use an OSS CAD Suite yosys ≥ v0.67; debug with `ecc log synthesis` |
| synthesis aborts at DFFLIBMAP with `uncaught exception during Yosys command invoked from TCL` | the current shell never loaded the ecc env (e.g. a non-interactive terminal), so ecc fell back to an old yosys on system PATH, which crashes parsing the ics55 liberty (the TCL wrapper swallows the exception detail) | Check the resolved Yosys path with `ecc doctor`. Use the managed command from §2.1 or check `CHIPCOMPILER_OSS_CAD_DIR` for a manual install. |
| placement fails with `ImportError: libxcb.so.1` | the X11 client library required by DreamPlace's draw_place module is missing (common on minimal systems) | install libxcb (Debian/Ubuntu: `apt install libxcb1`) and rerun — the flow resumes from the failed step |

## 9. Next Steps

- Try your own design: edit `top`/`rtl`/`clock_port`/`frequency_mhz` in `ecc.toml`; use a [filelist](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/README.md#using-filelist) for multi-file designs;
- Preset differences: `rtl2gds` (the complete 22-step synthesis-to-Harden chain; the synthesis-level LEC is not in the chain — insert it with `insert_steps = ["lec@synthesis"]`), `syn_sta` (synthesis only), and `synthesis_lec` (Synthesis + the inserted `lec@synthesis` SEC check, two steps);
- The PPA-optimization loop and batch sweeps are in §7; read the [QoR Reference](ecc-qor-ref.en.md) and [Sweep Reference](ecc-sweep-ref.en.md) to go deeper;
- Full command details in the **[ECC CLI User Guide](ecc-user-guide.en.md)** (`ecc doc ug`); extending the CLI is covered in [development.md](https://github.com/openecos-projects/ecc/blob/main/docs/development.md#extending-the-cli);
- Driving the flow directly via the Python API (`EngineFlow`): [examples/gcd/ics55flow.py](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/ics55flow.py).

---

*Use the reports from your own ICS55 v2 run to evaluate physical design results.*
