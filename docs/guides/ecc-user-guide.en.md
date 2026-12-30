# ECC CLI User Guide (all currently supported commands)

`ecc` is the project-oriented command-line entry point of ECOS Chip Compiler, covering the full RTL-to-GDS flow from project creation and validation through execution, inspection, parameter management, signoff and reporting. This guide covers the current source tree. Command outputs include captured results and marked examples.

- Source code: [chipcompiler/cli/](https://github.com/openecos-projects/ecc/tree/main/chipcompiler/cli/)
- For how to extend the CLI with new commands, see [development.md](https://github.com/openecos-projects/ecc/blob/main/docs/development.md#extending-the-cli)

## 0. Invocation

### Use a signed 9T snapshot

Use an existing [ecosup](https://github.com/openecos-projects/ecos-installer)
installation on Linux x86_64 (glibc 2.34+, fontconfig, libxcb). Verify the
client release and root keys through an independent trusted channel. Obtain
the signed 9T snapshot's SHA-256 and ECC commit from the release provider.
If the trusted client or a compatible snapshot is unavailable, use the
[source build](https://github.com/openecos-projects/ecc/blob/main/README.md#build-from-source). Older public bootstrap scripts may install an incompatible PDK.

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

### Pre-built CLI bundle (manual install)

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

The manual setup also needs Yosys, Sizer, Kepler Formal and the 9T PDK.
Follow §2.3 of the [tutorial](ecc-tutorial.en.md), then run
`ecc pdk verify --profile standard` and `ecc doctor`.

> `ecc` resolves the project from the current directory by default (wherever `ecc.toml` lives), so "launch from any folder" is the normal usage; to operate on a project from elsewhere, add `--project <dir>`.

**Directory defaults:** omit `--project` inside a project root. Inside a managed workspace
root, omit both `--project` and `--workspace`: the CLI discovers the ancestor project and
uses the manifest's workspace ID, not the directory basename. Explicit selectors take
precedence. Multiple workspaces still require selection when invoked from the project root.
For an external workspace, pass `--project` to identify its owner. Standalone workspaces can
run workspace commands such as `status`, but project reports require a real manifest.
Discovery applies to roots only, never arbitrary project subdirectories or global searches.

Commands with both project and workspace scopes, such as `param` and `macro`, default to
workspace scope when invoked inside a workspace. Invoke them from the project root for
project scope. `process --workspace` can also be omitted there; cancellation still requires
`--run-id`. Explicit positional lifecycle arguments for create/import/delete remain required (`workspace fork` asks for SOURCE and TARGET in a terminal).

### Running from source

```bash
# Nix (inside the ecc repository)
nix run . -- --help

# uv development environment (inside the ecc repository)
uv run ecc --help
```

## 1. General conventions

- Global: `ecc --version` (single version line), `ecc --help`.
- Project location: most project commands default to the current directory. `area-estimate` and `timing-estimate` require `--project DIR`. `--workspace <path>` accepts either a tool-managed, non-empty simple folder name or a complete absolute filesystem path. The path of a workspace whose flow has a Sizer step (`preplace`, `timing_optimization`; the default `rtl2gds` chain has both) must not contain whitespace, in the project directory or in the workspace name: Sizer cannot read such a path, so creating the workspace is refused with `workspace_path_whitespace` and `ecc check` warns about it beforehand; a flow without these steps (`syn_sta`) is not limited. A name keeps the project-local `<project>/<workspace-id>` layout; an absolute path creates or selects an external workspace and uses its basename as the new ID unless the path is already registered. A fresh project creates `default` on bare `ecc run`; a project with one active workspace auto-selects it, while one with multiple active workspaces requires `--workspace`. A named workspace is created and registered in `project.json` before its files are created. Legacy `runs/` projects are not migrated; create a new project and workspace. Each project has one `ecc.toml`; workspace inputs are copied to its own `origin/` directory at creation time.
- Structured output: `init`, `check`, `run`, `status`, `log`, `config`, `doctor`, `rtl`, `param`, `macro`, `pdk`, `project`, `workspace`, `process`, `flow`, `signoff`, `report`, `compare`, `edit`, `defview`, `chipview`, and `gdsview` accept `--plain` where documented, with human-readable TEXT by default. The experiment groups do not share one output switch: `sweep create/list/run/verify`, `explore rank/promote`, and `reproducible export` emit JSON directly; `sweep compare`, `reproducible report`, and `diagnose run` default to text and accept `--json`; `sweep show` and `reproducible inspect/verify` emit JSON (their `--json` option is accepted but does not change the payload); `explore export` prints the selected JSON/CSV/Markdown content, or a one-line JSON status when `--output` is supplied. None of these groups supports `--plain`.
- Values in `--plain` records: a boolean is written `true` / `false`; a list or mapping is written as JSON (for example `invalidated_steps='["place", "route"]'` once the shell-style quoting is undone), so a script parses it with a JSON parser and never evaluates it. A value that contains whitespace, `=`, `"` or `\` is wrapped in double quotes with `\"`, `\\`, `\n`, `\r` and `\t` escapes.
- Exit codes: 0 on success; 1 on business failure (error records look like `[error] error=<machine-readable-code>`). Complete registry:

| Exit code | Meaning | Emitted by |
|---|---|---|
| 0 | success (including advisory checks returning blocked/attention, a `no_op` run, and empty read-only queries) | all commands |
| 1 | business failure: validation, state, or execution error with a machine-readable error record on stdout/stderr | all commands |
| 2 | usage error: missing/invalid arguments, `--plain` combined with `--json`, unknown topic/profile/flow names | all commands |
| 6 | a required gate of a read-only quality check failed | `signoff check`, `sweep verify`, `diagnose run`, `reproducible verify` |
| 7 | at least one required gate is `unknown` and none failed, or no verified Pareto front was produced | `signoff check`, `explore promote --pareto` |
| 20 | `workspace_busy`: the target workspace is in use without `--no-wait` | mutating commands |
| 21 | `revision_conflict`: `--expected-revision` disagrees with the manifest revision | mutations with revision checks |
| 22 | `process_not_found`: the registered run process is stale and no live process holds the workspace lock | `ecc process` group |
| 23 | contract incompatible (reserved: the CLI itself never emits it; the GUI-side contract gate uses it when the runtime/CLI contract is unsupported) | — |
- Step names are the flow step names recorded in `home/flow.json`; `ecc status` / `ecc log` / `ecc report step` show and accept the same names: `synthesis / pre_floorplan / macro_placement / post_floorplan / preplace / placement / diff_opt / diff_sizing / cts / legalization / timing_optimization / routing / filler / lvs / drc / antenna_check / post_route_lec / rcx / sta / power_analysis / emir / harden`. Commands also accept aliases (`synth`, `place`, `route`, `timingopt`, `antenna`, `postlec`, …) and resolve them to these names. An inserted LEC (`[flow] insert_steps`) is named `lec@<step>` (`lec@synthesis`, `lec@timing_optimization`).
  A misspelled name returns `unknown_step` with the full list of available step names — copy one of them as printed.

### 1.1 Current directory defaults

```bash
cd /path/to/project
ecc status --workspace trial_a
cd trial_a
ecc status
ecc report project --json
```

Explicit `--project` and `--workspace` selectors take precedence. Relative paths,
including `--output`, are resolved from the directory where you invoke ECC.

- At a project root, commands that allow automatic selection can use the single active
  workspace. Specify the workspace when several are active.
- At a managed workspace root, ECC matches the directory path to the owning project's
  manifest, even if the workspace ID differs from the directory name or the first run
  has yet to create `home/flow.json`. For an external workspace, pass `--project /path/to/owner`.
- At a standalone workspace root, commands that accept a workspace path can use the
  current directory. A project report requires an owning project.
- From a subdirectory such as `home/` or `output/`, supply the selectors explicitly.

At a workspace root, parameter and macro edits default to that workspace. Run them at
the project root to edit project settings. At a workspace root, `process` commands can
infer the workspace. `process cancel` still requires `--run-id`. Positional
workspace names, such as the target of `workspace create`, remain required.

Run `ecc --help` for the command list or `ecc <command> --help` for options. See §1.7 for the command index.

## 1.5. doc — read the bundled guides in the terminal

`ecc doc` renders the bundled CLI guides directly in the terminal, so the full reference stays available offline inside packaged installations.

```bash
ecc doc config              # full configuration reference (rendered)
ecc doc ug --lang cn        # this guide, Chinese edition
ecc doc config --plain      # raw markdown, byte-for-byte
ecc doc tutorial
ecc doc tuning              # plan the next experiment from project measurements
```

- Choose `config` (configuration reference), `ug` (user guide), `tutorial` or `tuning` (project tuning). `--lang` selects `en` (default) or `cn`.
- On a terminal the rendered guide opens in a pager with highlighting (`$PAGER`, falling back to `less`/`more`; `LESS=FRX` is defaulted when unset so colors survive `less`). When piped it prints in full without colors.
- Invalid topic/language values are rejected by argument validation (exit 2).
- Default output keeps the rendered unicode layout even when piped; `--plain` prints the raw markdown unchanged (script-friendly).

## 1.6. Shell completion

`ecc` ships built-in shell completion for bash, zsh, fish, and powershell. Print the activation script and load it into the current session:

```bash
eval "$(ecc --show-completion)"     # auto-detects the current shell
```

- Add that line to `~/.zshrc` / `~/.bashrc` (or home-manager `initExtra`) to enable completion permanently. zsh requires `compinit` to be initialized first.
- On NixOS or other declaratively managed setups, prefer the `eval` line over `--install-completion`: the latter rewrites `~/.zshrc` / `~/.bashrc` in place, which fails on read-only rc symlinks and conflicts with home-manager.
- Flow step names complete for `ecc flow status` / `ecc flow edit` `--enable`/`--disable` and for `ecc run --from/--to/--only`.

## 1.7. Command index

Every command and subcommand at a glance (semantics, options, and examples in the linked section; the shared `--project`/`--workspace`/`--plain`/`--json` selector conventions in §1 and §1.1):

| Command | Purpose | Section |
|---|---|---|
| `ecc version` | show runtime, component, and tool versions (`--json` emits the machine-readable contract) | §2 |
| `ecc doc TOPIC` | read the bundled guides in the terminal (`config` / `ug` / `tutorial` / `tuning`) | §1.5 |
| `ecc gdsview` | open a workspace step's GDS in KLayout | §13 |
| `ecc defview` | generate geometry from a DEF or DEF.GZ | §13.5 |
| `ecc chipview` | open a workspace step's geometry snapshot in Chip Viewer | §14 |
| `ecc fe ...` | run the ECC-FE RTL frontend; the arguments go to `ecc-fe` unchanged | §14.5 |
| `ecc init NAME` | create a project skeleton | §3 |
| `ecc check` | validate project config, RTL sources, and PDK contents | §4 |
| `ecc run` | execute a flow (fresh/resume/range/single-step; project and workspace modes) | §5 |
| `ecc workspace list` | current state of every declared workspace | §6 |
| `ecc status` | quick run/step progress summary | §6 |
| `ecc log [STEP]` | list or view logs | §7 |
| `ecc config [STEP]` | view resolved project/step configuration | §8 |
| `ecc doctor` | environment self-check | §4 |
| `ecc check-update` | check whether a newer nightly build is available | §2.5 |
| `ecc capabilities` | List discovered tool adapters and flows | §4.5 |
| `ecc area-estimate` | Estimate mapped cell area with Yosys | §4.5 |
| `ecc timing-estimate` | Measure mapped area and zero-wireload timing | §4.5 |
| `ecc receipt` | Summarize saved experiment evidence | §6.6 |
| `ecc repro` | Replay a quarantined attempt in isolation | §6.6 |
| `ecc edit inspect / show / verify / apply / export / reset / pdn / net` | Inspect and edit layout wires and vias | §13.6 |
| `ecc rtl import` | import RTL/filelist into the project's `rtl/` | §8.5 |
| `ecc param edit / apply / list / show / set / unset / diff` | parameter management (project/workspace scopes); `edit` in the terminal | §9 |
| `ecc flow list / show / validate / status / edit` | inspect and validate registered flows; check and choose the project's steps (`skip_steps`) | §8.6 |
| `ecc macro set / remove / import / show` | manual macro placement | §9.5 |
| `ecc pdk set-root / show / verify / inspect / unset` | PDK path configuration and content verification | §10 |
| `ecc project apply / baseline / reconcile / set / unset / add / remove / show / doctor` | edit `ecc.toml` declarations, select the QoR baseline, manifest health check | §8.5 |
| `ecc process inspect / cancel / reconcile` | inspect, cancel, or reconcile run processes | §6.5 |
| `ecc workspace list / check / repair / execution / create / import / fork / archive / delete / reset-flow / refresh / reconcile-deletes` | workspace lifecycle management; `fork` continues an existing workspace from a step | §8.5 |
| `ecc signoff inspect / check / export` | signoff readiness, quality gates, package export | §11 |
| `ecc report summary / qor / checklist / step / snapshot / project` | design summary, QoR score, checklist, per-step evidence, snapshots, project matrix | §12 |
| `ecc report tuning` | compare measured PPA and preview changes | §12.8 |
| `ecc compare run` | compare two Engineering Snapshots | §12.6 |
| `ecc reproducible export / inspect / verify / report` | export/inspect/verify/summarize reproducible evidence packages | §11.5 |
| `ecc sweep create / show / list / run / compare / verify` | deterministic parameter sweeps | §11.5 |
| `ecc explore rank / export / promote` | rank, export, and promote candidates | §11.5 |
| `ecc diagnose run` | workspace diagnosis and recovery suggestions | §11.5 |

## 2. version — show versions

```bash
ecc version           # text
ecc version --json    # version and CLI contract as JSON
ecc --version         # single ecc version line
```

The first four lines are bundle metadata (Python package versions). The
`yosys` / `sizer` / `klayout` lines are resolved from the environment the
same way a flow run resolves them, and show the binary's own version, or
`not installed` / `unknown` when it is absent or cannot report one.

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

`--json` reports the seven fields of the ADR-D7 compatibility contract. Run `ecc version` for the tool inventory.
The example below shows a local bundle without build metadata. For a release
bundle, `commit` must match the commit published by the release provider.

```console
$ ecc version --json
{"schema_version": 2, "version": "0.1.0a12", "commit": "unknown", "cli_protocol_version": 2, "workspace_schema_version": 3, "pdk_schema": "ics55-v2", "supported_pdk_profiles": ["ics55-9t-lite", "ics55-9t-standard", "ics55-9t-full"]}
```

## 2.5. check-update — check for a newer nightly build

```bash
ecc check-update [--plain]
```

Compares the current build identity with the newest published nightly release. The stable public CLI exposes only `--plain`; the desktop build also carries a hidden `--json` option that is not part of the documented CLI surface. `status` is one of `update_available`, `up_to_date`, or `unknown`. Network or release-metadata failures degrade to `unknown` with exit code `0`, so an offline update check never breaks an automation workflow.

```console
$ ecc check-update --plain
schema_version=1 status=update_available current_version=0.1.0a12 ...
```

## 3. init — create a project

```bash
ecc init <NAME> [--project-name TEXT] [--design-name TEXT] [--example gcd] [--plain]
```

`ecc init gcd --example gcd` writes `rtl/gcd.v` and registers it as a project
input. The empty project below omits `--example`.

To register a legacy MPC kit in `project.json`, provide all five options together:
`--mpc-resource-id`, `--mpc-display-name`, `--mpc-version`, `--mpc-root`, and
`--mpc-design-index`. The index selects a design from the kit's `spec/spec.json.in`.

For an MPC66 user macro, select `--mpc-interface mpc66-v1` or
`--mpc-contract-version mpc66_v1`. You can add `--mpc-uid` and `--mpc-cell`, or supply
their values in `--mpc-macro-json PATH`. With `--mpc-root`, relative macro paths
resolve inside that root, and ECC looks for `macro.json` followed by `macro.json.in`
when no explicit macro path is supplied. The macro JSON may contain `uid`, `cell`,
and `interface`. Any values shared with the command line must agree.
`--mpc-resource-id`, `--mpc-display-name`, and `--mpc-version` default to
`mpc:mpc-user-kit`, `MPC66 User Kit`, and `v1`, respectively.

```bash
ecc init my-macro --mpc-interface mpc66-v1 --mpc-uid user-1 --mpc-cell my_macro
```

MPC66 projects use `clock` as their primary clock port. Their interface has two
scalar inputs (`clock` and `reset`), a 66-bit input (`io_in`), and two 66-bit
outputs (`io_out` and `io_oe`).

Creates `ecc.toml`, `project.json`, and `timing_constraints_template.tcl` under `NAME/`. No empty RTL or SDC directories are created; the workspace is created by the first `ecc run`:

```console
$ ecc init gcd
[init]
  project: gcd
  status: created
  path: gcd
  check: ecc check --project gcd
  run: ecc run --project gcd
```

`ecc init` selects `ics55` and leaves `pdk.root` empty in `ecc.toml`, even
when a PDK environment variable is set. To save a path for the project,
run `ecc pdk set-root DIR` inside it.

```toml
[design]
name = "gcd"
top = "gcd"
rtl = []                # set your source files or filelist before running
sdc = "timing_constraints_template.tcl"
# Optional entry inputs for non-RTL ranges:
# netlist = "inputs/gcd.v"
# golden_netlist = "inputs/gcd-golden.v"
# def = "inputs/gcd.def"
# spef = "inputs/gcd.spef"

[pdk]
name = "ics55"           # requires the mainline ICS55 v2 (9T) PDK
root = ""                # use the environment variables described in §10

[flow]
# preset: rtl2gds | syn_sta | synthesis_lec
preset = "rtl2gds"
# lec_engine: kepler_formal
lec_engine = "kepler_formal"
# Steps the run skips. `ecc flow status` lists the steps and checks a selection;
# `ecc flow edit` picks them in a checkbox list and rewrites this section.
skip_steps = ["diff_opt"]
# Run-time only: at most this many independent steps of one stage run at once
# (default 4; 1 = one at a time). See section 8.6.
max_parallel_steps = 4
```

Bind your RTL with `ecc project set design.rtl /path/to/filelist.f --project gcd`.
Edit the timing template's five fields to set clocks and constraints; its default
primary clock is `clk` at 100 MHz. `project.json` is maintained by ECC.

## 4. check — validate the project configuration

```bash
ecc check [--project DIR] [--workspace NAME] [--plain]
```

Validates required `ecc.toml` fields (design/pdk/flow), the PDK name and contents (tech LEF/LEF/liberty, plus the resources the flow target's steps need, such as the GDS layer map for `filler` and `harden` — the same PDK checks `ecc run` applies), and every declared RTL source file (missing sources fail the check). With `--workspace NAME` the check runs against the effective configuration resolved for that declared workspace (manifest fallback and entry-layer range applied) instead of the bare project. Without `--workspace`, a project that has no active workspace yet is checked as the bare project, a single active workspace is selected automatically, and several active workspaces require `--workspace` (`workspace_required`).

Explicit fields must use their documented TOML types. For example, `design.sdc` must be
a string path. An invalid type fails the check and prevents fresh workspace creation.

```console
$ ecc check        # PDK not ready
[check]
  fail pdk.root is required
  inspect: ecc check
rc=1

$ ecc check        # once everything is ready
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

### Environment self-check: ecc doctor

`ecc doctor` checks every dependency in one command — 8 components total (PDK, yosys, yosys-slang, bundled ecc-tools/dreamplace, required Sizer, the kepler-formal equivalence checker, and optional KLayout) — reporting pass/fail per component with remediation hints; only **required** failures produce a non-zero exit:

```bash
ecc doctor [--project DIR] [--plain|--json]
```

```console
$ ecc doctor          # outside a project, set a PDK environment variable for this probe
[status]
  doctor: environment
  status: attention          # ok = all pass / attention = only optional failures (rc=0) / failed = required failure (rc=1)
  checked: 8
  failed: 0                  # `failed` counts required failures only; optional ones go to `attention`
  attention: 1
  run: ecc run
  component: yosys
  status: pass
  detail: ~/.local/oss-cad-suite/bin/yosys
  component: yosys-slang
  status: pass
  detail: read_slang frontend available
  component: ecc-tools       # remaining components: dreamplace / sizer / kepler-formal /
                             # pdk (required); klayout (optional)
  ...
```

- `kepler-formal` (required): the equivalence checker of every LEC step (inserted `lec@<step>` checks and post_route_lec). Resolved from `CHIPCOMPILER_KEPLER_FORMAL_ROOT` first (the root-level `kepler-formal` wrapper or `bin/kepler-formal`), then from PATH.
- `klayout` (optional): its Python module supports legacy flow thumbnails, and
  its GUI executable is used by `gdsview`. The command accepts an explicit GUI
  executable through `KLAYOUT_BIN` and otherwise searches `PATH`.

`--json` emits a record array: a summary record first, then one record per component with `component`, `status`, `required`, and `detail`:

```console
$ ecc doctor --json
[
  {
    "doctor": "environment",
    "status": "ok",
    "checked": 9,
    "failed": 0,
    "attention": 0,
    "run": "ecc run"
  },
  {
    "component": "yosys",
    "status": "pass",
    "required": true,
    "detail": "~/.local/oss-cad-suite/bin/yosys"
  },
  ...
]
```

For a fresh or `--overwrite` target, `ecc run` preflights components derived from the target flow's actual step-tool mapping (steps skipped via `skip_steps` never have their tools probed): every flow preflights bundled ecc-tools; synthesis adds Yosys; placement/legalization adds DreamPlace; Timing optimization adds Sizer (including `rtl2gds`); an enabled LEC step (`post_route_lec`, or one inserted with `[flow] insert_steps`) probes kepler-formal. A missing component fails fast with `env_not_ready`:

```console
$ ecc run
[error]
  env_not_ready
  reason: yosys: Yosys executable not found. ...
  preset: rtl2gds
  doctor: ecc doctor
rc=1
```

Notes:

- Inside a project, `ecc doctor` uses the PDK selection order in §10. Outside a
  project, set `ECC_PDK_ROOT` or `CHIPCOMPILER_ICS55_PDK_ROOT`. If both are
  empty outside a project, `doctor` skips the PDK probe.
- The synthesis step still fails fast internally on slang problems (the log reports `yosys slang frontend check failed`); inspect afterwards with `ecc log synthesis`.
- For missing managed tools, run `ecosup doctor --verify-integrity` and check the signed snapshot in §0 before reinstalling.

### Manual checklist (fallback when doctor is unavailable)

`ecc check` covers only "project config (required design/pdk/flow fields) + **PDK contents** (tech LEF / LEF / liberty) + every declared RTL source"; it **does not check external tools**. Verify manually:

| Dependency | Check command | Ready when |
|---|---|---|
| Python components (ecc-tools / dreamplace, bundled with the CLI) | `ecc version` | `ecc_tools` / `dreamplace` show a version instead of `unknown` |
| PDK (ics55) | `ecc check` | `status: checked`; if liberty is missing run `make unzip` per the README |
| Yosys (synthesis) | `which yosys && yosys -V`, or `echo $CHIPCOMPILER_OSS_CAD_DIR` | either works (`CHIPCOMPILER_OSS_CAD_DIR` pointing at OSS CAD Suite takes priority) |
| Yosys slang frontend | `yosys -Q -T -p "help read_slang"` | output does **not** contain `No such command` (builtin since yosys ≥ v0.67; older builds need a loadable slang plugin) |
| KLayout GUI (only needed by `gdsview`) | `KLAYOUT_BIN=/path/to/klayout ecc gdsview --help` or `command -v klayout` | executable resolves; run from a desktop session |
| Sizer (required by `ecc doctor`; needed by the Timing optimization step in the complete rtl2gds chain) | `which Sizer`; optionally `echo $CHIPCOMPILER_ECC_SIZER_ROOT` | both the executable and a root containing `src/sizer_os.tcl` must resolve; the root may be configured or discovered from the binary. Fresh or `--overwrite` `rtl2gds` targets preflight Sizer; existing workspaces and `--workspace` reruns skip preflight, so a missing binary can still fail mid-flow |
| kepler-formal (required by `ecc doctor`; probed when the selected range enables LEC/post_route_lec equivalence checks) | `echo $CHIPCOMPILER_KEPLER_FORMAL_ROOT`; `which kepler-formal` | either resolves the executable (the root-level wrapper or `bin/kepler-formal` under the root) |

A copy-paste self-check snippet:

```bash
ecc version                                                     # 1. Python components
ecc check                                                       # 2. config + RTL + PDK
which yosys >/dev/null || [ -x "$CHIPCOMPILER_OSS_CAD_DIR/bin/yosys" ] \
  && echo "yosys: OK" || echo "yosys: missing (install OSS CAD Suite and export CHIPCOMPILER_OSS_CAD_DIR)"
yosys -Q -T -p "help read_slang" 2>&1 | grep -q "No such command" \
  && echo "slang frontend: missing (needs yosys >= v0.67 or a working slang plugin)" \
  || echo "slang frontend: OK"
```

Notes:

- Check the selected root and its source with `ecc pdk show`, then check the
  standard ICS55 installation with `ecc pdk verify --profile standard`.
- ECC-Tools / DreamPlace ship as Python wheels (`ecc-tools-bin`, `ecc-dreamplace`) bundled in the CLI package; a normal install is all they need.

## 4.5. Tool discovery and early estimates

`ecc capabilities --json` lists the discovered adapters, capabilities and flow catalog.
Use these estimates to screen a design before running the physical flow.

```bash
ecc area-estimate --project gcd --json
ecc timing-estimate --project gcd --top-paths 10 --json
```

Both require `--project DIR` and accept `--top`, `--clock`, `--frequency-mhz` and
`--output-dir`. `area-estimate` uses Yosys (`fast-estimate-v1`) without creating
a workspace. Resolve any black boxes before trusting an area estimate.
`timing-estimate` (`fast-timing-v1`) adds zero-wireload post-synthesis timing
and accepts `--sdc FILE`. Routed delays still require post-route STA.

## 5. run — execute a flow

### 5.1 Project mode (regular)

```bash
ecc run [OPTIONS]
  --project TEXT     project directory (defaults to cwd)
  --workspace TEXT   create, select, or resume a workspace name or absolute path
  --resume           continue from the first non-successful step
  --from TEXT        re-execute from a step, or pair with --to for a new range workspace
  --to TEXT          inclusive final step with --from or --resume
  --only TEXT        run exactly one persisted step
  --force            re-execute an already successful --only step
  --preset TEXT      flow preset override for this run only (not written back to ecc.toml), e.g. --preset syn_sta
  --overwrite        overwrite an existing run (only deletes genuine ECC run directories, with safety checks)
  --set KEY=VALUE    parameter override, repeatable (e.g. --set placement:place.target_density=0.65), recorded in the run provenance
  --plain            key=value output for scripting
  --json             the records as a JSON array; a failed run carries its whole failure record (§5.4)
  -v, --verbose      terminal progress also shows each finished stage of a step and, for a failed step,
                     the step-log lines around the error (§5.4)
```

Automation options (used by ECOS Studio and CI drivers; optional for interactive use): `--expected-revision N` fails with `revision_conflict` (exit 21) when the workspace revision moved, `--command-id TEXT` stamps the mutation for idempotency/audit (a command repeated with the same id and the same arguments returns the first result without applying the change again; a different request under that id is `idempotency_conflict`; `--expected-revision` is part of the request only when it is given), `--no-wait` never blocks on a busy workspace (other mutation errors instead of waiting), `--run-id`/`--runtime-id` name the registered run process, and `--log-file PATH` redirects the whole run's stdout/stderr into a restricted-mode run log owned before preflight. The same revision/wait flags recur on other mutating commands (`param apply`, `macro import`, `workspace …`); `signoff export` accepts `--expected-revision` and `--no-wait`, but not `--command-id`. Runs registered this way are controlled with `ecc process` (§6.5).

For a fresh or `--overwrite` workspace, the pipeline reads `ecc.toml` → resolves only the design files required by the entry step plus PDK/parameters → preflights bundled ecc-tools plus the selected tools → records the workspace in `project.json` → creates it under `<project>/<workspace-name>` when the selector is a name, or at the exact absolute path when the selector is a path → copies its declared design inputs to `origin/`, writes the resulting step configuration, and executes the selected flow. An absolute workspace selector must be a complete external directory whose parent already exists; its basename becomes the new workspace ID unless the path is already registered. An existing valid workspace at an external path can be registered and resumed with the same command. A workspace never stores a second project input manifest. Existing workspaces resume their persisted flow without rewriting its inputs or step configuration. `rtl2gds` is the full step chain (synthesis→pre_floorplan→macro_placement→post_floorplan→preplace→placement→diff_opt (skipped by default: `[flow] skip_steps` defaults to `["diff_opt"]`)→diff_sizing→cts→legalization→timing_optimization (sizer)→routing→filler→lvs→drc→antenna_check→post_route_lec (kepler-formal)→rcx→sta→power_analysis→emir→harden; Harden emits GDS + Abstract LEF + timing LIB); `[flow] insert_steps` adds LEC checks, `lec@synthesis` among them (§8.6). `antenna_check` and `emir` are advisory steps: an incomplete analysis is reported but does not by itself stop the remaining flow.

#### External workspace paths

Pass the complete absolute directory directly as the `--workspace` path argument when the workspace directory must live outside the project. It refers to the complete workspace directory, not a parent directory:

```bash
# Existing behavior: create and register the workspace below the project.
ecc run --project /projects/gcd --workspace <project-local-path>

# Create and run a tool-managed workspace outside the project.
ecc run --project /projects/gcd \
  --workspace /data/ecc-runs/gcd/archive

# Once registered, select the external workspace by its registered ID.
ecc run --project /projects/gcd --workspace archive --resume
ecc status --project /projects/gcd --workspace archive
```

The path must be absolute. `ecc` creates only the final directory, so its parent must already exist; an existing non-empty directory must already be a valid ECC workspace. The project root and its legacy `runs/` directory are protected targets, and a path that contains the project directory is rejected. A workspace ID cannot be rebound to another path, and a path already declared for another ID cannot be reused. Use `ecc workspace import` to register an existing workspace without running or modifying it.

The `synthesis_lec` preset runs Synthesis and its RTL check, `lec@synthesis`:

```console
$ ecc run --preset synthesis_lec
[workspace]
  workspace id: default
  status: success
  workspace: /tmp/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

$ ecc run --workspace default          # everything already succeeded → nothing to do (no_op)
[workspace]
  workspace id: default
  status: success
  workspace: /tmp/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default
```

The run summary record carries `no_op: true` (visible in `--plain` output; the `--resume`/`--only` selector paths also carry an `executed_steps` list). If `ecc.toml` and the baseline values recorded in `project.json` effectively disagree (for example `pdk.root` resolving to a different PDK than the one recorded by the first run, or `flow.preset` differing from the workspace's declared range), a `warning: ...` line (`config_layer_diverged`) is prepended to the summary block; it does not affect the execution result.

**Target reconciliation on an existing workspace**: on a repeat `ecc run`, an explicit
start/end range in `home/params.toml` remains the target, including for bounded forked
workspaces in a project declaring `flow.preset`. Otherwise the project preset or the
workspace's persisted target governs. An explicit `--preset` overrides the saved range.
The CLI aligns the persisted ledger with that target:

- the persisted steps are a **prefix** of the target and not finished yet → resume, **auto-extending** to the target end when necessary (for example a workspace first created with `--preset synthesis_lec` while `ecc.toml` says `rtl2gds` with `insert_steps = ["lec@synthesis"]`: a subsequent bare `ecc run` continues from the current progress and completes the physical flow; without that insertion the target lacks the workspace's `lec@synthesis`, a `flow_mismatch`);
- the persisted range ⊇ the target and every step succeeded → `no_op` (a default resume never re-runs the wider persisted range past the target end);
- the target and the persisted flow **diverge** (neither a prefix nor a superset) → `flow_mismatch`; rebuild with `--overwrite` as the error suggests, or use a new `--workspace`.

Parameter and selector boundaries:

- `--set KEY=VALUE` only takes effect when **creating** a workspace and is recorded in `home/cli-param-overrides.json`; on an existing workspace it reports `set_requires_fresh_run` (suggesting `--overwrite` or a new `--workspace`);
- `[params.*]` in `ecc.toml` likewise no longer applies to an existing workspace (the workspace reuses the `home/params.toml` captured at creation), in which case a `params_ignored_on_existing_run` warning is attached;
- `--preset` only affects the target of the current invocation and is **not written back** to `ecc.toml`:

```console
$ ecc run --preset bogus  # invalid preset (ecc.toml is not modified)
[error]
  unsupported_preset
  preset: bogus
  presets: rtl2gds, syn_sta, synthesis_lec
  inspect: ecc config
rc=1
```

Typical usage:

```bash
ecc run                                        # create default; auto-select and resume when a single active workspace exists
ecc run --workspace baseline --preset rtl2gds  # create a named complete-flow workspace
ecc run --workspace syn-only --preset syn_sta  # synthesis-only single-step workspace
ecc run --workspace cts-only --from cts --to cts      # new range workspace (alias spellings are fine)
ecc run --workspace cts-route --from cts --to routing # same; both ends accept aliases
```

When creating a range workspace, only the design inputs required by the **entry step** are validated: Synthesis needs `rtl`; post_route_lec needs `netlist` + `golden_netlist`; pre_floorplan needs `netlist`; macro_placement, post_floorplan, preplace, place, diff_sizing, CTS, legalization, Timing optimization, route, filler, RCX, drc, lvs, and Harden need `def` + `netlist`; sta additionally needs `spef`; `sdc` is validated only when declared. `antenna_check` and `emir` require `def` and `netlist`. EMIR also consumes upstream grid and power data. `power_analysis` requires `def`, `netlist`, and `spef`. Missing inputs report `step_input_missing`:

```console
$ ecc run --from cts --to routing          # new range but def/netlist are missing
[error]
  step_input_missing step_input_missing: cts requires design.def
  step_input_missing step_input_missing: cts requires design.netlist
rc=1
```

For example, to reuse the post-floorplan artifacts from existing workspace `2` and create a workspace that runs only placement through routing, declare the **matching pair** of DEF and gate-level netlist as the new workspace's entry inputs before creating the range flow:

```bash
PROJECT=~/projects/benchmark/gcd
STEP_DIR=$(python3 -c 'import json,sys; print(next(s["directory"] for s in json.load(sys.stdin)["steps"] if s["name"] == "post_floorplan"))' < "$PROJECT/2/home/flow.json")
SOURCE="$PROJECT/2/$STEP_DIR/output"

ecc project set design.def "$SOURCE/gcd_post_floorplan.def.gz" --project "$PROJECT"
ecc project set design.netlist "$SOURCE/gcd_post_floorplan.v.gz" --project "$PROJECT"
ecc run --project "$PROJECT" --workspace floorplan-2-place-route \
  --from placement --to routing
```

`ecc run` has no `--def` or `--netlist` flag; a range entry reads `design.def` and `design.netlist` from `ecc.toml`. This registers `floorplan-2-place-route` in `project.json`, copies the two files into the new workspace's `origin/`, and runs placement through routing without rerunning post_floorplan. The first two commands change project-level `ecc.toml`, so they also affect later fresh workspaces. If those fields were previously absent, restore the default project entry after creation with `ecc project unset design.def --project "$PROJECT"` and `ecc project unset design.netlist --project "$PROJECT"`.

### 5.2 Workspace mode (debugging / re-runs)

```bash
ecc run [--workspace NAME] [--resume [--to STEP] | --from STEP [--to STEP] | --only STEP [--force]]
```

- `--resume`: continue from the first non-successful step (the default when no selector is given);
- `--from STEP`: on an existing workspace, re-run a step and its suffix; pair it with `--to STEP` to run an inclusive persisted range;
- on a new workspace, `--from` and `--to` must be supplied together and dynamically build the inclusive flow range;
- `--only STEP [--force]`: run exactly one step; `--force` re-runs it even if it already succeeded;
- `--resume`, `--only`, and a range are mutually exclusive; a fresh range cannot be combined with `--preset`, `--resume`, `--only`, `--force`, or `--overwrite`; `--workspace` may be combined with `--project`;
- `--workspace` accepts either a single-segment name or an absolute path. Absolute paths create or register an external target; after registration, all workspace-scoped commands can use the manifest's declared ID;
- **`--from`/`--only`/`--to`** take a step name or one of its aliases (section 1). A misspelled name reports `unknown_step` with the full list of available names:

```console
$ ecc run --workspace default --from synthsis   # misspelled step name
[error]
  unknown_step unknown step 'synthsis'; available steps: synthesis, lec@synthesis, pre_floorplan,
  macro_placement, post_floorplan, preplace, placement, diff_sizing, cts, legalization,
  timing_optimization, routing, filler, lvs, drc, antenna_check, post_route_lec, rcx, sta,
  power_analysis, emir, harden
  workspace: /tmp/gcd/default
```

- the workspace is modified in place: the re-run steps' `output/` is replaced and downstream steps are marked `Unstart` (output files are retained for later runs). When a step's subdirectory was never created (for example a missing tool left it `Incomplete`), selectors refuse to run and report `step_unavailable`.

```bash
ecc run --workspace default --resume               # continue from the first non-successful step
ecc run --workspace default --from cts --to routing  # re-run an inclusive range
ecc run --workspace default --only placement           # run exactly one step (no_op if already successful)
ecc run --workspace default --only placement --force   # force a re-run of that step even if successful
ecc run --workspace default --from synthesis       # re-run the whole persisted suffix from the top
```

Misused selectors produce clear errors (all rc=1):

```console
$ ecc run --resume            # the project has no workspaces yet
[error]
  selector_requires_workspace

$ ecc run --to routing          # --to cannot appear on its own, without --from
[error]
  flow_range_requires_pair

$ ecc run --from cts          # on a fresh target --from must be paired with --to
[error]
  flow_range_requires_pair

$ ecc run --force             # --force belongs to --only alone
[error]
  force_requires_only

$ ecc run --from cts --to routing --preset rtl2gds   # a fresh range conflicts with other selectors
[error]
  selector_conflict

$ ecc run --workspace a/b     # a relative path is invalid; use a simple name or an absolute path
[error]
  invalid_workspace invalid_workspace: 'a/b' is not a single workspace name
```

### 5.3 run error-code quick reference

| Error code | Trigger | Remediation |
|---|---|---|
| `run_exists` | the target directory already exists but is not a valid ECC workspace (no `home/flow.json`) | `--overwrite` (with safety checks) or a different `--workspace` |
| `overwrite_refused` | the `--overwrite` target is not a genuine ECC workspace directory | inspect the directory contents and clean it up manually |
| `invalid_workspace` | the workspace name contains `/`, is a relative path, is `.`/`..`, or is longer than 200 bytes; or the directory is not a loadable workspace | use a simple name (e.g. `myproject`) or a complete absolute path / inspect the directory (e.g. `/home/user/myproject`) |
| `workspace_required` | the project has multiple active workspaces but no `--workspace` was given | pass one of the names listed in the error |
| `workspace_not_declared` | the `--workspace` name does not match an id declared in `project.json` (including aliases pointing at a declared path) | use the declared id given in the error |
| `workspace_path_not_absolute` | the import path is not absolute | pass an absolute workspace directory to `workspace import` |
| `workspace_path_unsafe` | the path is the project root, the legacy `runs/` directory, contains the project directory, or has no existing parent | choose a safe directory whose parent already exists |
| `workspace_path_whitespace` | the path of a new workspace contains whitespace and its flow has a Sizer step (`preplace`, `timing_optimization`), which cannot read such a path | use a project directory and a workspace name without spaces, or give the workspace an absolute path without spaces |
| `workspace_id_conflict` | the workspace ID is already declared at a different path | use the declared ID/path or choose another directory basename |
| `workspace_path_conflict` | the canonical path is already declared for another workspace ID | use the declared ID or choose another directory |
| `workspace_not_importable` | an existing directory is not a supported ECC workspace, or its design/PDK identity does not match the project | point to a valid workspace for this project |
| `workspace_conflict` | a workspace with the same name is already declared at another path | choose a different name |
| `workspace_registration_failed` | registering the new workspace in `project.json` failed (unwritable manifest, …) | make `project.json` writable and retry |
| `legacy_workspace_unsupported` | `ecc run` on a legacy `runs/` project | create a new project and workspace |
| `selector_requires_workspace` | `--resume`/`--only` used directly on a brand-new project | run `ecc run` once first |
| `selector_conflict` | `--resume`/`--from`/`--only` combined, or a fresh range combined with `--preset` etc. | keep a single selector |
| `flow_range_requires_pair` | `--to` appears alone; or `--from` without `--to` on a fresh target | supply the missing pair argument |
| `force_requires_only` | `--force` without `--only` | add `--only STEP` |
| `unsupported_preset` | `--preset` is not in the supported list | pick from the `presets:` listed in the error |
| `step_input_missing` | the entry step of a fresh target is missing inputs such as `rtl`/`netlist`/`def`/`spef` | fill in the corresponding `[design]` fields in `ecc.toml` |
| `unknown_step` | the selector step name is not in the persisted flow | copy an available step name from the error |
| `step_unavailable` | the selected step has no usable subdirectory in the workspace (its creation failed earlier) | fix the environment first (`ecc doctor`), then rebuild with `--overwrite` |
| `flow_mismatch` | the target flow diverges from the workspace's persisted flow | rebuild with `--overwrite`, or use a new `--workspace` |
| `set_requires_fresh_run` | `--set` used on an existing workspace | `--overwrite` or a new `--workspace` |
| `env_not_ready` | the preflight of a fresh/`--overwrite` target finds a required tool missing | fix per the `ecc doctor` output |
| `config_error` other than `step_input_missing` | `ecc.toml`/manifest parameter validation failed | use `ecc check` to see the offending fields |

### 5.4 When a step fails, and the run event log

When a step does not finish, ECC records why in the step's ledger record (`home/flow.json` and the step's `state.json`). `ecc run`, `ecc status` and `ecc diagnose run` all report it from there:

| Field | Meaning |
|---|---|
| `failed_step` | the first step that did not finish (`ecc run` only) |
| `failure_kind` | `tool_error`: the tool reported a failure; `tool_crash`: the tool was killed by a signal (SIGSEGV, SIGABRT, …); `outputs_missing`: the tool finished but did not write the step outputs; `cancelled`: the run was cancelled while the step ran; `interrupted`: the ECC process stopped before the step finished (recorded when the run is reaped, §6.5); `engine_error`: ECC itself could not run or record the step; `input_error`: a design input or setting is wrong; `missing_tool`: the step's tool is not installed (these two only with a recognized cause, below); `gate_blocked`: the step did not run because the checklist of a step before it is blocked (the step keeps its state) |
| `reason` | one line saying why: the first of the errors the step log ends with, or what ECC observed. When that error may not be the reason, it follows as `Possible reason: …` |
| `reason_log` | where `reason` is, relative to the workspace: `<step log>:<line>`, or only `<step log>` when no log line is the reason |
| `failure_code`, `hint` | when ECC recognizes the cause: its stable code, and what to do about it (table below) |
| `log_cmd` | the command that shows the step log |
| `resume_cmd` | the command that runs the flow again from the failed step (`ecc run` only) |

```console
$ ecc run --plain        # design.top misspelled in ecc.toml
workspace_id=default status=failed ... failed_step=synthesis failure_kind=tool_error reason="ERROR: Module `gcd_wrong' not found!" reason_log=01_synthesis_yosys/log/synthesis.log:78 log_cmd="ecc log synthesis --workspace default" resume_cmd="ecc run --workspace default --resume"
```

TEXT output shows the same as `failed step:`, `reason:` and `at:` lines. On a terminal, the progress also shows it right under the failed step, with the evidence lines and their line numbers:

```console
> synthesis (yosys)
✗ synthesis (yosys) incomplete 0:00:02
  log: 01_synthesis_yosys/log/synthesis.log
  inspect: ecc log synthesis --workspace default
  reason: ERROR: Module `gcd_wrong' not found! (tool_error)
    78 ERROR ERROR: Module `gcd_wrong' not found!
    79 ERROR ERROR: TCL interpreter returned an error: Yosys command produced an error
```

`ecc run -v` adds a `· <stage> <state> <runtime>` line for each finished stage of a step and, under a failed step, up to 50 step-log lines around the last error (`ecc log STEP` shows the whole log). `--json` (on `run` and `status`) adds `failure`, the whole record:

```json
"failure": {
  "kind": "tool_error",
  "summary": "ERROR: Module `gcd_wrong' not found!",
  "message": "synthesis(yosys) worker reported failure: step synthesis reported failure",
  "log": "01_synthesis_yosys/log/synthesis.log",
  "evidence": [
    {"line": 78, "level": "error", "text": "ERROR: Module `gcd_wrong' not found!"},
    {"line": 79, "level": "error", "text": "ERROR: TCL interpreter returned an error: Yosys command produced an error"}
  ]
}
```

Only the errors the step log ends with explain a failure: tools also print errors they recover from, and messages repeated ten times or more are left out. `summary` is the first of these errors, and `evidence` keeps the first one and the last two distinct others (`level` `error` or `crash`). When the step was killed, did not write its outputs, or failed in ECC itself, `summary` says that first and gives the error as a possible reason. Lines of an earlier attempt are not used. For a crash it also keeps the two warnings before it that most likely explain it, such as `[WARNING STA-0366] port 'clock_x' not found.` before a Sizer SIGSEGV. A log that does not end with an error contributes its last three lines instead, after any errors the tool went on after (`level` `context`, or `warning`). Each line is at most 300 characters. Error and warning lines are recognized in the formats the integrated tools print — Yosys `ERROR:`/`Warning:`, OpenSTA-style `[ERROR XXX-nnnn]`/`[WARNING XXX-nnnn]`, the ECC-Tools `Error`/`Warn` tags, Python logging and tracebacks, `file:line: error`, crash signals — after removing terminal colors; a line that merely contains the word "error" (`"error": null`, `0 errors`) is not one. `ecc log STEP` highlights the same lines (§7).

Recognized causes. For these, the record also has `code` and `hint` (`failure_code`/`hint` in the run and status records; a `hint:` line in TEXT output), and the kind of the cause replaces the kind ECC observed. A cause that is only likely keeps the kind ECC observed, and its `hint` starts with `Likely cause, not certain:`.

| `code` | kind | Recognized from | Hint |
|---|---|---|---|
| `synthesis.top_not_found` | `input_error` | Yosys ``ERROR: Module `X' not found!`` | the closest module name of the RTL, or the modules it defines |
| `synthesis.module_not_found` | `input_error` | Yosys ``ERROR: Module `X' referenced in module `Y' in cell `Z' is not part of the design.`` | the module that instantiates it and the cell; the closest module name of the RTL; add the file to `design.rtl` or correct the name |
| `synthesis.rtl_error` | `input_error` | Yosys `<file>:<line>: ERROR: …` | the file and line Yosys reports (for a syntax error it can be the line after the mistake) |
| `timing.port_not_found` | `input_error` | the synthesis check `ERROR: clock target 'X' of the timing constraints is not a port …`, or `[ERROR STA-nnnn] port 'X' not found.`; with `[WARNING STA-nnnn] …` before a crash without another error, a likely cause | check the ports the timing file (`design.sdc`) names |
| `step.input_missing` | `input_error` | `… cannot run: missing …` | declare the input in `[design]`, or start the range at a step that produces it |
| `tool.not_found` | `missing_tool` | `… executable not found …` | `ecc doctor` |
| `resource.out_of_memory` | `tool_crash` | an out-of-memory message (`std::bad_alloc`, `MemoryError`, `Cannot allocate memory`, `out of memory`) | free memory, or lower `[flow] max_parallel_steps` |
| `step.killed` | `tool_crash` | the step worker exited with SIGKILL (code -9) and no out-of-memory message says why. The code says what ECC observed: nothing tells who sent the signal | most often the system's out-of-memory killer (then free memory, or lower `[flow] max_parallel_steps`); a person or another program can also have killed it (`kill -9`, a job time limit, a container memory limit): then run the step again |
| `checklist.prerequisite_blocked` | `gate_blocked` | the checklist gate kept the step from running | the blocked items of the earlier step; `ecc report checklist` shows why |

A design input fixed in the project (`ecc project set …`, an edited RTL or timing file) does not reach an existing workspace by itself: the workspace keeps the inputs it was created with until `ecc workspace refresh NAME` rebuilds it from `ecc.toml` (§8.5); then run it again. A new workspace takes the fixed inputs directly.

What to do next depends on the kind. After `cancelled` or `interrupted`, `ecc run --workspace NAME --resume` runs the step again as it was, and that is the `next_actions` of `ecc diagnose run`. After `missing_tool`, `next_actions` is `ecc doctor`. For any other kind, rerunning unchanged fails again: read the reason and hint (and `ecc log STEP`, the only `next_actions` then), fix the cause, then run the `resume_cmd` that the failed run printed (after `ecc workspace refresh` for a design input).

**Settings a tool ignored.** A step can succeed while its tool overrides a setting on its own; ECC recognizes such decisions in the step log and keeps them in the step's ledger record (`notices`, each `{"code", "message", "level", "param", "values"}`). A notice is a `warning` when somebody chose the setting (in the project, the workspace or the run) and it did not take effect, and `info` when the setting was at its default, which asks for nothing. `ecc run` reports the warnings of the steps it ran as warning records, `kind=warning warning=<code> steps=<steps> reason=<message>` (TEXT: `warning: <steps>: <message>`): steps whose notices say the same share one record. `ecc status` gives each step's warning codes as `notices` (`--json` adds `notice_details`, with the `info` notices too). The one recognized so far:

```console
$ ecc run --from synthesis --to timing_optimization --set placement:place.target_density=0.3 --plain
...
kind=warning warning=place.target_density_ignored steps="[\"placement\"]" reason="place.target_density 0.3 is below the design utilization 0.571, so DreamPlace placed at 0.571 instead; set place.target_density to at least 0.571 to choose the density."
```

The steps after placement that place again (`diff_sizing`, `legalization`, `timing_optimization`) run at the default density, which DreamPlace replaces in the same way when the design is denser: their notices are `info`, and the run prints no warning for them. With `place.target_density` left at its default the run prints no such warning at all; the event log keeps the `step.notice` events at level `info`.

**Run event log.** A run registered with a run id (every `ecc run` of a project with a `project.json`; `--run-id` names it, otherwise ECC picks one) appends its events to `log/<run_id>.events.jsonl` in the workspace as they happen, one JSON object per line. The run record names the file in `run_id` and `events`. Each event has `schema_version`, `seq`, `time`, `run_id`, `event`, `level` (`info` / `warning` / `error`) and `message` (one line to show a person), plus `step`/`tool` on step events and `data` when there is any:

| `event` | `data` |
|---|---|
| `run.started` | `intent`, `steps`, `ecc_version`, `pid` |
| `step.started` | `log`: the step log, relative to the workspace |
| `stage.updated` | the stage that started or finished inside the step: `name`, `state`, `runtime`, `peak memory (mb)` |
| `step.skipped` | `status` |
| `step.finished` | `status`, `runtime`, `peak_memory_mb`, `checklist_status`, and `failure` (the record above) for a step that did not finish; `level` is `warning` for an advisory step that did not pass |
| `step.progress` | every 30 seconds while a step runs: `elapsed_s`, `line` (the last line of the step log); for a DreamPlace placement also `iteration`, `hpwl`, `overflow` |
| `step.metrics` | after a step that succeeded: `metrics`, each `{"id", "value", "unit"}` (the step's `analysis/qor_metrics.json`); the message names the metrics the step itself measured |
| `step.parameters` | after a step that used parameters not at their defaults: `parameters`, each `{"param", "value", "default", "source"}` (from the step's `params.json`) |
| `step.notice` | a decision the step's tool made on its own (`level` `warning`, or `info` when the setting was at its default): `code`, `param`, `values`. `place.target_density_ignored`: DreamPlace ignored a `place.target_density` below the design utilization and placed at the utilization |
| `run.finished` | `status` (`succeeded` / `failed` / `cancelled` / `interrupted`), `executed_steps`, `failed_steps`, and `error` (the engine's own error text) when the run stopped on one; the message names the first failed step with the kind and reason of its failure record |

```console
$ jq -c '{event, level, message}' default/log/<run_id>.events.jsonl | tail -3
{"event":"step.started","level":"info","message":"synthesis (yosys) started"}
{"event":"step.finished","level":"error","message":"synthesis (yosys) failed (input_error): ERROR: Module `gcd_wrong' not found!"}
{"event":"run.finished","level":"error","message":"run failed at synthesis (input_error): ERROR: Module `gcd_wrong' not found!"}
```

The file can be followed while the run goes (`tail -f`). Writing it never fails a run: when it cannot be written, the run goes on and logs one warning.

## 6. status — show run and step status

```bash
ecc workspace list [--project DIR] [--plain|--json]
ecc status [--project DIR] [--workspace NAME] [--plain|--json]
```

`ecc workspace list` derives each `status` from the runtime registry and the saved flow ledger, not the legacy `workspaces[].status` in `project.json`. Archived entries show `archived` first. Otherwise `running` or `orphaned` takes precedence over `flow_state` (`not_started`, `in_progress`, `ongoing`, `success`, `failed`, `missing` or `corrupt`). `--json` and `--plain` expose both `flow_state` and `run_state` even for archives. `active` means not archived, not necessarily running. A missing or damaged workspace affects only its row.

`status` is the lightweight progress check; for the full per-step evidence
report use `ecc report step` (§12.4). `--workspace` is the name of an existing
managed workspace and may be combined with `--project`. `--json` emits the
step records as a JSON record array. A step that did not finish carries
`failure_kind`, `reason` and `reason_log` (TEXT shows `reason:` and `at:` under
the step); `--json` adds the whole `failure` record (§5.4).

```console
$ ecc status
[status]
  workspace id: default
  status: failed
  workspace: /tmp/gcd/default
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
    placement (dreamplace) incomplete
      log: ecc log placement --workspace default
    cts (ecc) unstart
      log: ecc log cts --workspace default
    ...

$ ecc status --plain
workspace_id=default status=failed workspace=/tmp/gcd/default flow_state=failed run_state=idle inspect_cmd="ecc status --workspace default" log_cmd="ecc log --workspace default"
step=synthesis tool=yosys status=success runtime=0:0:17 log_cmd="ecc log synthesis --workspace default"
step=lec@synthesis tool=kepler_formal status=success runtime=0:0:1 log_cmd="ecc log lec@synthesis --workspace default"
...
```

The first `ecc status` record separates `run_state` from `flow_state`. It reports execution even for an archived workspace (`archived=true`):

- `running`: a live local process or a remote registration (`running_remote`, not verified locally). Before the first `flow.json` appears, the command returns 0 with `flow_state=missing`.
- `orphaned`: a stale local registration, a recoverable `Ongoing` step without a registration in a managed workspace, or an invalid registration (`invalid_runtime`). Check `runtime_issue` and use `reconcile_cmd` only when offered. Queries never repair state.
- `idle`: `status` retains the ledger aggregate `success / partial / failed / ongoing / unstart` (`partial` means successful and unstarted steps coexist), or `missing / corrupt` for an unavailable ledger. A readable ledger returns 0 and includes step details even for an orphan; an unavailable ledger returns 1 except during startup as described above.

Step states are `success / incomplete / unstart / ongoing / pending / invalid`. An unproven synthesis-level LEC fails the step and stops the flow.

## 6.5. process — inspect, cancel, or reconcile run processes

Runs launched with the automation options (`--run-id`, `--no-wait`, `--log-file`; §5.1) register
themselves in the project manifest so a detached or crashed run stays observable:

```bash
ecc process inspect [--run-id ID] [--project DIR] [--workspace NAME] [--plain]
ecc process cancel --run-id ID [--force] [--project DIR] [--workspace NAME] [--plain]
ecc process reconcile [--run-id ID] [--no-wait] [--project DIR] [--workspace NAME] [--plain]
```

- `inspect` reports the live runtime-process entry for the selected workspace (or one `--run-id`): run id, runtime id, pid, and log path — or `process_not_found` when the registered identity is stale and nothing live holds the workspace lock.
- `cancel` requests cancellation of the registered run: by default it sends a pid-verified cancel signal; no further step starts, and every step still running (all running steps of a parallel stage) has its tool process stopped and is recorded `incomplete`, after which the run ends; `--force` sends SIGTERM to the run's whole process group (the run must still own its independent process group, otherwise `process_identity_changed`).
- `reconcile` repairs the persisted flow after a crashed or killed run: steps whose subprocess died without a terminal state are recovered to a consistent state and the stale registered entry is cleared; the record lists `recovered_steps`. Use it when a `workspace_busy` or stale-process error no longer reflects reality.

All three accept the standard `--project`/`--workspace` selectors; `--no-wait` on reconcile skips blocking on the manifest lock (returning `workspace_busy` instead of waiting).

```console
$ ecc process inspect --workspace trial     # no registered run process
[error]
  process_not_found No runtime process is registered
rc=22
```

## 6.6. Saved experiments and isolated replay

`ecc receipt --workspace DIR` reads saved evidence without executing steps.
Markdown goes to stdout by default. Use `--format json` or `--output FILE` for automation.
`ecc repro ATTEMPT_ID --workspace DIR --dry-run` inspects a quarantined attempt's
replay manifest. Select a specific `--invocation ID` if needed. Omit `--dry-run`
to execute in an isolated sandbox (`--out DIR`, `--json`). Both commands use workspace directories.

## 7. log — view logs

```bash
ecc log [STEP] [--project DIR] [--workspace NAME] [--plain|--json]
ecc log STEP --errors [--limit N]
ecc log [STEP] --events [--run-id ID] [--type TYPES] [--level LEVEL] [--limit N]
```

Without STEP it lists all log files (the run-level flow log plus each step's log, with tail previews); with STEP it prints that step's log content (TEXT mode highlights the error and warning lines, recognized as in §5.4).

`ecc log STEP --errors` keeps only the error, crash and warning lines of the step log, each with its line number, and by default the last 50 of them (`--limit N` for another number); without such lines it reports `log_status: no_errors`. For a failed step it starts with the reason ECC recorded (`failure_kind`, `reason`, `reason_log`, and `failure_code`/`hint` for a recognized cause, as in `ecc status`; TEXT: `reason:`, `at:`, `hint:`): the reason is not always a line of the log, for example when the tool raised an exception instead of printing an error. The lines are the ones recognized in §5.4, so it fits a quick look, or an agent that should not read a log of thousands of lines. `ecc log STEP` without `--errors` still shows the whole log.

`ecc log --events` shows the run event log (§5.4) of the latest run of the workspace, or of `--run-id ID`. With STEP it keeps that step's events; `--type` keeps the given event types (comma-separated, e.g. `step.finished,step.notice`), `--level` the events at or above `info`, `warning` or `error`, and `--limit N` the last N. `--json` gives each event as written, `data` included; `--plain` and TEXT give its flat fields. A workspace without an event log reports `log_status: no_events`, an unknown `--run-id` the error `run_not_found`.

```console
$ ecc log synthesis --errors
[log] step=synthesis errors and warnings
  source: 01_synthesis_yosys/log/synthesis.log
  78 error ERROR: Module `gdc' not found!
  79 error ERROR: TCL interpreter returned an error: Yosys command produced an error
  inspect: ecc log synthesis --workspace default

$ ecc log --events --level warning
[events] log/f942f8be-4226-47c0-a45d-c641affd122f.events.jsonl
  11:18:55 warning step.notice      placement (dreamplace): place.target_density 0.4 is below the design utilization 0.511, so DreamPlace placed at 0.511 instead; ...
```

The run log (`log/<design>.<time>`) has one line per event, `<time> <LEVEL> <message>`: the workspace and its parameters when the workspace is loaded, then for each step run alone `== <tool> - begin step - <step> ==`, `[STEP] … worker started`, `[RESULT] … state=… runtime=… mem=…` and `== … end step … ==` (steps that run in parallel only have the `[STEP]`/`[RESULT]` lines), and one table of the step states when the run ends. `DEBUG` lines are notes for troubleshooting that are normal, such as a step without metrics. Warnings and errors are also written to stderr as `WARNING: <message>`. The structured record of a run is its event log (§5.4). STEP accepts a step name (`synthesis`) or an alias (`synth`); a step that has not run yet (no log file) reports `log status: missing`, and a misspelled name reports `unknown_step`.

```console
$ ecc log
[logs]
  run  log/gcd.2026-09-03_17-34-35
    tail:
      flow : /path/gcd/default/home/flow.json
      name | tool | state | runtime
      Synthesis | yosys | Success | 0:0:15
  inspect: ecc log --workspace default
  synthesis  01_synthesis_yosys/log/synthesis.log
    tail:
      synthesizing gcd...
  inspect: ecc log synthesis --workspace default

$ ecc log synthesis
[log] step=synthesis
  source: 01_synthesis_yosys/log/synthesis.log
        synthesizing gcd...
  inspect: ecc log synthesis --workspace default

$ ecc log nosuchstep
[error]
  error
  step: nosuchstep
  status: unknown_step
  inspect: ecc status --workspace default
rc=1
```

## 8. config — view the resolved configuration

```bash
ecc config [STEP] [--project DIR] [--workspace NAME] [--plain|--json]
```

`--workspace` scopes the step view to an existing managed workspace; the project-level view remains
project-scoped and reads `ecc.toml` from the project directory. LEC steps, `lvs`, `post_route_lec`,
`power_analysis`, and `harden` have no step-specific configuration (Tcl-driven, tool-default, or
reusing `db_ecc.json`).

Without STEP it prints the project-level configuration (`ecc.toml` keys + resolved absolute paths); with STEP it lists the configuration files actually in effect for that step under the workspace's `config/`.

```console
$ ecc config --plain    # project level (excerpt)
config=design.name scope=project value=gcd resolved=gcd source=ecc.toml
config=design.top scope=project value=gcd resolved=gcd source=ecc.toml
config=pdk.name scope=project value=ics55 resolved=ics55 source=ecc.toml
...

$ ecc config pre_floorplan  # step level
[config]
  step:
    db_ecc.json (config)
      path: default/config/db_ecc.json
  inspect: ecc config pre_floorplan
    floorplan_ecc.json (config)
      path: default/config/floorplan_ecc.json
  inspect: ecc config pre_floorplan
```

## 8.5. project / workspace — edit project declarations and refresh workspaces

`ecc project` updates the project-root `ecc.toml` and, for manifest projects, keeps `project.json.base_design` in sync; it does not touch already-created workspace snapshots. Legacy/virgin projects write only `ecc.toml`. The supported keys cover `[design]` `name`, `top`, `rtl`, `netlist`, `golden_netlist`, `def`, `sdc`, `spef`, `clock_port`, and `frequency_mhz`, plus `pdk.name`, `pdk.root`, and `flow.preset`:

```bash
ecc project set <KEY> <VALUES...>     # set one declaration (rtl takes a list and replaces it wholesale)
ecc project unset <KEY>               # remove one declaration
ecc project add design.rtl <FILES...>     # append RTL sources (design.rtl only)
ecc project remove design.rtl <FILES...>  # remove RTL sources (design.rtl only)
ecc project show [KEY]                # show declarations stored in ecc.toml
ecc project apply [--set KEY=VALUE...] [--unset KEY...] [--add-rtl FILE...] [--remove-rtl FILE...]
                                      # atomically apply several edits in one manifest revision
ecc project baseline <WORKSPACE_ID> [--reason TEXT]   # select the workspace whose saved QoR is the project baseline
ecc project reconcile                 # repair provable project intermediate states (e.g. half-finished deletes)
ecc project doctor [--fix]            # cross-check project.json against workspace directories; --fix repairs
```

With a five-group timing file in `design.sdc`, the first `primary_clocks` declaration
supplies the clock target and frequency. `project set` and `project apply` still write
`[design] clock_port` / `frequency_mhz`, but print `warning=timing_inputs_override_design`
because these declarations do not override the timing file. Edit its `create_clock`
command and create a new workspace to change the clock.
Older workspace snapshots may store clocks in `sdc.clock_list`. Use `primary_clocks`
in new timing input files. ECC rejects simultaneous definitions in both fields.

For manifest projects, `project set`/`unset`/`add`/`remove` use the same atomic update path
and immediately sync `project.json.base_design`. `project apply` batches multiple edits so
they land in a single atomic manifest update (no half-applied combination on failure). `project
baseline` records which declared workspace's saved QoR later runs compare against. `project
doctor` (not to be confused with the environment `ecc doctor`, §4) reports missing
directories, unreadable workspaces, and unregistered workspace directories. Execution
state, flow ranges, and parameters are owned by workspace files; cached manifest fields
are not compared or rewritten. It exits 1 while inconsistencies remain. `--fix` removes
missing-directory entries and registers unregistered directories; unreadable workspace
files require manual restoration and their registrations are preserved.

### Importing RTL into a project

`ecc rtl import` copies design inputs into the project-owned `rtl/`
directory and updates both `ecc.toml` and `project.json`. This is the preferred
setup before opening the project in ECOS Studio, because a later Workspace can
use project-local inputs without depending on the original source directory:

```bash
ecc rtl import \
  --filelist /designs/gcd/sources/sources.f \
  --project /projects/gcd

ecc rtl import \
  --verilog /designs/gcd/top/gcd.v \
  --verilog /designs/gcd/common/defs.vh \
  --project /projects/gcd
```

For a filelist, paths are resolved relative to the filelist's directory. The
filelist and referenced files are copied below `<project>/rtl/` while retaining
their relative layout. The copied filelist is rewritten to reference only
project-local paths. Each `+incdir+` directory is imported with all the files below
it: a directory below the filelist's directory keeps its relative path, any other
one (`../common`, an absolute path) is placed under `rtl/` by its name and its
directive is rewritten; a directory that does not exist is rejected with
`rtl_incdir_not_found`. Existing targets are rejected unless `--force` is passed.
Unsupported recursive/library filelist options (`-f`, `-v`, and `-y`) must be
expanded before import.

A design that passed the ECC-FE frontend flow is imported from its handoff
manifest, the `handoff.json` that `ecc-fe handoff` writes (or the directory
that holds it):

```bash
ecc rtl import \
  --from-fe /designs/core/handoff/default \
  --project /projects/core
```

The manifest is the only thing read of the ECC-FE project. The sources and
headers it lists are copied below `<project>/rtl/` with their layout, and
`rtl/design.f` is written with the include directories, defines (`+define+`)
and parameter overrides (`-G NAME=value`) of the design. `design.top` and
any clock port and frequency provided by the manifest are recorded in
`[design]`. The import is refused when:

| Error | Meaning |
| --- | --- |
| `fe_handoff_not_found`, `fe_handoff_invalid` | There is no manifest at the path, or it is not one `ecc-fe` wrote. |
| `fe_handoff_unsupported_version` | The manifest has a schema version this ECC does not read. |
| `fe_handoff_incomplete` | The frontend flow had not completed (`ecc-fe handoff --allow-incomplete`). |
| `fe_handoff_file_missing`, `fe_handoff_file_changed` | A listed file is gone, or no longer the content the frontend checked; run `ecc-fe handoff` again. |
| `fe_handoff_unsupported` | The design uses library directories (`-y`). |

Timing constraints the manifest names (`ecc-fe handoff --sdc`, or the
frontend project's `design.sdc`) are imported when they are an ECC timing
input, the five TOML strings of `timing_constraints_template.tcl`: the file
is copied to `<project>/constraints/` and becomes `design.sdc`. ECC does not
read a full SDC/Tcl script, so one is not translated: the design is imported
without it, the project's `design.sdc` stays as it was, and the import warns
with `fe_handoff_sdc_not_imported`. Put its commands into the five fields of
the project's timing input.

The import writes the clock port and the frequency of the manifest into
`[design]`, and its record gives the frequency the project runs at
(`frequency_mhz`). A project whose `design.sdc` timing input declares the
primary clock takes both from there instead:

- The import updates the `ecc init` template, or an unchanged template
  generated by an earlier handoff import. It sets the handed-off port and
  clock period (`1000 / frequency_mhz`) in `primary_clocks`.
- An edited timing input is kept. When its clock port or its frequency is not
  the design's, the import warns with `clock_port_mismatch` or
  `fe_handoff_frequency_mismatch`; edit `primary_clocks` in the timing input.
- The frequency is not compared with a timing input that came with the
  handoff.

When the handoff identifies a design without a clock and has no timing input
of its own, ECC can detach its template, clear the old clock port and enable
`flow.no_clock`. A later import with a clock clears the no-clock setting if
the importer owns it. Explicit settings and settings from earlier ECC versions
whose origin cannot be verified are kept. Review any
`fe_handoff_clock_mode_mismatch` or timing warning before creating a new
workspace.

The command writes `design.rtl` in `ecc.toml` and updates
`project.json.base_design.rtl_list` plus the origin input metadata. Verify the
project before creating a Workspace:

```bash
ecc check --project /projects/gcd
ecc workspace create default --project /projects/gcd
```

If a Workspace already exists, importing new RTL does not mutate that
Workspace. Rebuild it explicitly from the updated project inputs:

```bash
ecc workspace refresh default --project /projects/gcd
```

ECOS Studio can then open `/projects/gcd/project.json`; its Workspace creation
flow consumes the project-local RTL declarations. Do not delete or move the
`rtl/` directory after import without updating `ecc.toml`.

All subcommands accept `--project DIR` and `--plain`. Real outputs:

```console
$ ecc project set design.def inputs/gcd.def
[status]
  project field: design.def
  value: inputs/gcd.def
  status: set
  source: ecc.toml

$ ecc project add design.rtl rtl/alu.sv
[status]
  project field: design.rtl
  value: ['rtl/gcd.v', 'rtl/alu.sv']
  status: added
  source: ecc.toml

$ ecc project remove design.rtl rtl/alu.sv
[status]
  project field: design.rtl
  value: ['rtl/gcd.v']
  status: removed
  source: ecc.toml

$ ecc project unset design.def
[status]
  project field: design.def
  status: unset
  source: ecc.toml

$ ecc project set design.bogus x      # unknown key
[error]
  unknown_project_field
  key: design.bogus
rc=1

$ ecc project add design.name x       # add/remove exist only for the rtl list
[error]
  unsupported_project_collection only design.rtl supports add/remove
  key: design.name
rc=1
```

`ecc workspace import WORKSPACE --path DIR --project PROJECT` registers an existing ECC workspace in `project.json` without running it, changing files below it, or moving it. `WORKSPACE` is the logical ID used by all later commands; `--path` is required and must be an absolute complete workspace directory. Import inspects the persisted flow, status, design, PDK, and parameter state read-only before atomically registering the path:

```bash
ecc workspace import archive \
  --project /projects/gcd \
  --path /data/ecc-runs/gcd/archive

# The imported workspace is now selected by ID.
ecc status --project /projects/gcd --workspace archive
ecc run --project /projects/gcd --workspace archive --resume
```

Import rejects malformed or incompatible workspaces, duplicate IDs/paths, protected paths, and unsupported legacy projects. If an `ecc.toml` project has no `project.json` yet, a successful import creates the schema-v1 manifest before registering the workspace.

`ecc workspace refresh NAME --project DIR` rebuilds a workspace already declared in `project.json` from the current `ecc.toml`, without running the flow. It replaces the workspace's copied inputs, tool configuration, state, and artifacts at the path already declared in the manifest; run `ecc run --workspace NAME` afterwards. Before replacing anything, it compares the managed JSON configs and `macro_location.tcl` with `home/config-derived-manifest.json`. If one changed since the last derivation, refresh returns `derived_configs_modified`, lists the files, and leaves the workspace intact. Review the edit and either express it through `ecc param`/`ecc macro`/`ecc.toml` or pass `--force` to discard it. A workspace predating the manifest has no comparison baseline, so its first refresh proceeds. `ecc run --workspace NAME --overwrite` remains the explicit rebuild-and-run shortcut:

```console
$ ecc workspace refresh default
[status]
  workspace id: default
  status: refreshed
  workspace: /tmp/gcd/default
  run: ecc run --workspace default

$ ecc workspace refresh nosuch
[error]
  workspace_not_declared workspace_not_declared: unknown workspace 'nosuch'; declared workspaces: default
rc=1

$ ecc workspace refresh default --force   # intentionally discard detected config edits
$ ecc workspace refresh default --keep-backup   # keep the replaced tree as an archived .replace-backup-* sibling
```

Changes to entry inputs, PDK paths, and `flow.preset` must go through refresh, because they alter the workspace's input snapshot or flow structure. For parameter-only tweaks on an existing workspace there is also `ecc param edit --workspace NAME` or `ecc param set KEY VALUE --workspace NAME` (§9), which do not touch `ecc.toml`.

### Workspace lifecycle: create, fork, archive, delete, reset

The remaining `ecc workspace` subcommands manage the declared lifecycle without running the flow:

```bash
ecc workspace create <NAME> [--path DIR] [--from STEP] [--to STEP] [--set KEY=VALUE...]
                                    # create and register an empty managed workspace (no run)
ecc workspace fork [SOURCE] [TARGET] [--from STEP] [--to STEP] [--bounded]
                                    # continue a new workspace from an existing one's state;
                                    # without TARGET, chosen in the terminal
ecc workspace archive <NAME>        # mark the workspace archived: kept on disk, out of auto-selection
ecc workspace delete <NAME> [--delete-directory]
                                    # remove the manifest entry; --delete-directory also removes the files
ecc workspace reset-flow <NAME>     # clear persisted flow state so the next run starts from scratch
ecc workspace reconcile-deletes     # finish half-completed workspace deletions after a crash
```

When `delete` keeps the directory, the project records that it was intentionally unregistered.
`project doctor --fix` and `project reconcile` honor that record. Use `workspace import`
to register the retained directory explicitly.

`reconcile-deletes` operates on the whole project and does not accept `--workspace`.
Run it from the project root, or specify the project with
`ecc workspace reconcile-deletes --project /path/to/project`; zero or multiple workspaces
are supported. Only staging directories with valid delete-intent records are processed:
restore the directory if its manifest entry remains, or remove staging if the entry is gone.
With no pending deletions, the command succeeds without changes.

`create` is what `ecc run` does before executing, split out for GUI/automation flows that
register the ID first; `--from/--to` declare a bounded range and `--set` records parameter
overrides at creation (the same fresh-run semantics as `ecc run --set`). On a workspace that
already exists, `create` never runs a step: it reports the workspace (`status=refreshed`)
and leaves its saved flow as it is, also when `--from/--to` are given, and it rejects
`--set` with `set_requires_fresh_run`. `fork` copies the
source workspace, with its parameters, into `<project>/<TARGET>` and registers where it came
from in `project.json` (`source_workspace_id`, and `branch_from` with the source and `--from`
step); the source is not modified. Each workspace keeps one linear flow, so iterating on a
step is a chain of forks: fork, change parameters, run, compare, and fork the better one
again. `--from STEP` resets that step and all later steps, retaining earlier
completed states and outputs. To continue from a selected output, pass the **next runnable
step**; for example, `ecc workspace fork source trial --from pre_floorplan` retains the
Synthesis output. Omitting `--from` or naming the first step resets all steps by default.
The fork skips copying historical artifacts of steps it resets.

`--to STEP` normally creates a bounded flow: `home/flow.json` contains only the inclusive
`--from`/`--to` range (starting at the first step if `--from` is omitted). When `harden` is
the source flow's final step, `--to harden` behaves like omitting `--to` unless you add
`--bounded`. A bounded fork freezes the entry netlist, DEF and constraints in `origin/`
and removes out-of-range step directories except those still needed as inputs, such as
RCX's corner SPEFs for STA. For example,
`ecc workspace fork source trial --from pre_floorplan --to macro_placement` creates
exactly those two steps, using the source Synthesis output as input.

The fork result reports `mode` (`full_reset`, `continuation` or `bounded`), `preserved_steps`
(steps whose state is kept) and `reset_steps` (steps prepared for rerun), in flow order.
A bounded fork reports an empty `preserved_steps` and only the selected range in `reset_steps`;
retaining input directories does not restore upstream ledger rows. Retrying the same request
with the same `--command-id` returns the original summary.

The fork's snapshot uses the target
Workspace ID and starts at revision 1. Workspace-local parameter changes can then be applied
with `ecc param edit --workspace trial` or `ecc param apply --workspace trial --set KEY=VALUE ...`,
without modifying the source.

Before reusing pre-route steps, check `parameters.preview.firstAffected` in
[project tuning](project-tuning.en.md). Use `workspace fork --from routing` for
a routing change whose earliest affected step is `routing`. After applying it
in the fork, `run --resume` continues the saved scope and `run --from routing --to sta`
stops at STA. Check the parent identity, retained step generations, manifests
and artifact paths. If ECC reports `Invalid committed design path`, preserve
the evidence and investigate the source. Never edit a sealed `rsp.json` inside
`.generations` or bypass manifest validation.

Without TARGET (in a terminal, with text output), `ecc workspace fork [SOURCE]` asks for what
it lacks: the source workspace (with each one's status, steps done, and what it was forked
from), the step to rerun from (`t` also picks the last step to build, as `--to` does), and the
name (a free `<SOURCE>-<n>` is suggested). The step table shows which steps the fork keeps,
reruns, and does not build. The summary forks on `y`, or on `e` forks and opens the parameter
editor (§9) on the new workspace with only the parameters of the steps it reruns, so a change
cannot reset the steps it keeps. `--project DIR` selects the project as usual; one without a
workspace fails with `workspace_fork_no_source`, and a SOURCE that cannot be forked (no flow
steps or no Engineering Snapshot) with `workspace_fork_source_unavailable`. `--from`/`--to` require SOURCE and TARGET; without a terminal
the command fails with `workspace_fork_requires_terminal`. Scripts, agents and ECOS Studio pass
SOURCE and TARGET; the former name `ecc workspace derive` still works for them.
`archive` is the preferred way to
retire a workspace from auto-selection (instead of editing `project.json` by hand); `delete`
unregisters it and optionally removes the directory. A directory that `delete` kept is
still a workspace on disk: `create` or `ecc run` under the same name registers it again
with its saved state. To start from an empty workspace instead, delete with
`--delete-directory` or run with `--overwrite`. When the directory of a declared
workspace has already been removed, `delete` drops the entry (there is no revision left to
check), while `archive`, `reset-flow` and `refresh` answer `workspace_missing` and name
`ecc workspace delete` and `ecc workspace create` as the ways out. The automation flags apply where
relevant (`--expected-revision` on archive/delete/reset-flow; `--command-id` and `--no-wait`
on the creating/branching subcommands; §5.1), and a mutation on an in-use workspace fails
with `workspace_busy` (exit 20).

```console
$ ecc workspace create trial
[status]
  workspace id: trial
  status: refreshed
  workspace: /tmp/gcd/trial
  run: ecc run --workspace trial

$ ecc workspace create trial    # entry inputs missing (create validates them like run)
[error]
  step_input_missing step_input_missing: design.rtl does not exist: /tmp/gcd/rtl/gcd.v
rc=1

$ ecc project baseline trial --reason "first experiment"
[status]
  project: baseline
  status: selected
  workspace: trial

$ ecc workspace fork trial branch_a --from placement
[status]
  workspace id: branch_a
  status: forked
  source workspace id: trial
  workspace: /tmp/gcd/branch_a
  workspace revision: 1
  run: ecc run --workspace branch_a
```

### Workspace health and execution

`ecc workspace list` reads the project registry. Use `ecc workspace check NAME`
to inspect flow inputs and the environment. Preview a proposed repair with
`ecc workspace repair NAME --action ACTION --dry-run` and review the report
before using `--apply`. `ecc workspace execution NAME` shows execution settings
and uses `--step-subprocess` or `--no-step-subprocess` to enable or disable parallel checks without resetting results.

## 8.6. flow — inspect the registered flow catalog

```bash
ecc flow list [--plain|--json]
ecc flow show <FLOW_ID> [--project DIR] [--plain|--json]
ecc flow validate [--flow FLOW_ID] [--project DIR] [--plain|--json]
ecc flow status [--enable STEP]... [--disable STEP]... [--insert lec@STEP]... [--remove lec@STEP]... [--project DIR] [--plain|--json]
ecc flow edit [--enable STEP]... [--disable STEP]... [--insert lec@STEP]... [--remove lec@STEP]... [--max-parallel-steps N] [--yes] [--project DIR] [--plain|--json]
```

`flow list` prints every registered flow preset and its ordered steps (`rtl2gds`, `syn_sta`,
`synthesis_lec`) as `flow_step` records with `ordinal`, `skippable`, and `default skipped`
flags — the same catalog `ecc run --preset` selects from. `skippable` marks the steps that
are optional by design (`diff_opt`, `timing_optimization`, `post_route_lec`); any step
may be skipped when the rest can still run, which `ecc flow status` checks. `flow show FLOW_ID` filters to one
preset (`unknown_flow`, exit 2, for an unregistered name). `flow validate` checks the flow
definitions and step metadata and emits one `flow_validation` record per flow; all three are
read-only and need no running workspace.

```console
$ ecc flow show rtl2gds
[result]
  record: flow_step
  flow id: rtl2gds
  step id: Synthesis
  ordinal: 0
  skippable: False
  default skipped: False
  ...                            # all canonical steps in order; diff_opt is skipped by default

$ ecc flow validate
[status]
  record: flow_validation
  status: valid
  flow id: rtl2gds
  step count: 22
  ...                            # one record per remaining flow

$ ecc flow list --json
[
  {
    "record": "flow_step",
    "flow_id": "rtl2gds",
    "step_id": "synthesis",
    "ordinal": 0,
    "skippable": false,
    "default_skipped": false
  },
  ...
]
```

`flow status` and `flow edit` work on the project's own step selection, which they read from
`ecc.toml` `[flow]` (like `ecc param`). `[flow] skip_steps` may name any step of the rtl2gds
chain (aliases such as `synth`, `cts`, `TimingOpt` are accepted; unknown names are rejected).
Whether a selection can run is decided by each step's required design data, optional design
data, and what it provides:

- An enabled step that lacks required design data is a config error: `ecc check`, `ecc run`,
  and workspace creation reject it, and the fix hint names the disabled steps to re-enable
  (skipping `legalization` and `timing_optimization` gives
  `routing requires legal; enable timing_optimization or legalization`).
- A step that lacks only optional data runs with degraded results and is reported as a
  `flow_step_degraded` warning (skipping `cts` warns
  `route runs with degraded results without clock_tree; enable CTS`, likewise for sta,
  power_analysis, and Harden; routing/STA then use the pre-CTS ideal-clock timing constraints).
- The preset's final step is the flow target and cannot be skipped (Harden for `rtl2gds`,
  Synthesis for `syn_sta`), nor can an explicit range start (`params.toml [flow] start`,
  `ecc run --from`, `project.json` `start_step`). The first step can: skipping `synthesis`
  enters the run at `pre_floorplan` with the declared `[design] netlist`; the entry
  step's inputs are checked as before.
- `lec` is no longer a chain step: an LEC is inserted (below). Existing files that still list
  `lec` in `skip_steps` keep working; the entry is ignored.
- Skipping a signoff checker (drc, lvs, sta) leaves no signoff evidence: `ecc signoff check`
  reports that gate as `unknown`, never pass.
- Existing workspace ledgers are never re-filtered; a new selection applies to the next fresh
  or `--overwrite` run.

**Inserted LEC checks (`[flow] insert_steps`).** Besides skipping steps, a selection can insert
an LEC check after a design-building step: `insert_steps = ["lec@synthesis", "lec@cts"]`. An
LEC changes nothing and the steps after it keep reading the step before it, so it can follow any
step from `synthesis` to `routing` (`synthesis`, `pre_floorplan`, `macro_placement`,
`post_floorplan`, `preplace`, `placement`, `diff_opt`, `diff_sizing`, `cts`, `legalization`,
`timing_optimization`, `routing`); `filler` has `post_route_lec`. No other step can be inserted: the design-building steps run once each, and the signoff analyses need the
final layout. Repeated buffering does not need extra steps: `diff_opt` alternates sizing and
buffering rounds itself (`place.diff_optimization_flows`).

- An entry is `lec@STEP` and accepts the step aliases (`lec@timing_opt`). The inserted step is
  named `lec@<step>` (`lec@timing_optimization`); use that name
  with `ecc run --only`/`--from` and `ecc log`.
- `lec@synthesis` checks synthesis: it compares the RTL Synthesis read (its filelist, else its
  RTL file) with the synthesized netlist. kepler-formal reads RTL only for sequential
  equivalence, so this check runs in SEC mode (`format: sv2v`, `verification: sec`); it applies
  no reset sequence and, like Synthesis, defines `SYNTHESIS`. Editing the RTL, or any file it reads
  (filelist sources, nested filelists, included headers), makes the proof stale. In our tests kepler-formal's SEC caught mutations of a small registered
  design but proved three hand-made RTL mutations of `gcd` equivalent to the correct netlist
  (one inverted a 16-bit output), so treat a pass as weaker evidence than the netlist checks.
- Any other inserted LEC compares the netlist of the step it follows (the gate) with the golden
  netlist `post_route_lec` uses: the declared `design.golden_netlist`, else the synthesis-mapped
  netlist, else the original input (combinational LEC).
- It runs with `[flow] lec_engine` (kepler-formal) and, like `post_route_lec`, stops the flow when
  it does not prove equivalence.
- It runs exactly when its step runs: skipping the step skips the check, a range that ends at the
  step (`ecc run --to cts`) includes it, and `ecc run --only cts` does not. It cannot bound a range
  itself.
- It is part of the workspace's flow target (`home/params.toml` `[flow] insert_steps`): adding
  or removing one makes an existing workspace a `flow_mismatch`; apply it with `--overwrite` or
  a new workspace. It is declared in `ecc.toml`. `project.json` still lists `LEC` as a
  skippable step: a workspace entry whose declared `skip_steps` keeps it runs `lec@synthesis`,
  and a range ending at `LEC` ends at Synthesis plus that check. ECOS Studio does not
  recognize other inserted steps yet (follow them with the CLI).
- Its result is an item of its step checklist; only `post_route_lec` goes into the signoff
  package.

**Parallel steps (`[flow] max_parallel_steps`).** Steps that share a stage number (the `#`
column of `flow status`) are independent analysis steps, and `ecc run` runs them in parallel: on
a fresh run, on resume and with `--from`. Runs started from ECOS Studio are `ecc run` runs, so
the project's value applies to them too; Studio shows one of the running steps as the current
one. `max_parallel_steps` is the most of them that run at once. It is a positive integer
(default 4); `1` runs them one at a time. The engine's memory throttle still applies below it:
it budgets at least 4 GB per step and keeps 20% of the available memory (at least 1 GB) in
reserve, so a run can use fewer workers than the setting allows. The value is read from
`ecc.toml` at run time only: it is never stored in a workspace and never changes which steps an
existing workspace counts as selected, so editing it affects the next `ecc run` and nothing that
already ran. `ecc config` shows it as `flow.max_parallel_steps`. When a step of a stage fails
(other than an advisory step, `antenna_check` or `emir`, ending `incomplete`), its siblings already
running finish, none of the stage's remaining steps starts, and the run stops after the stage;
the reported failed step is the first failed one in flow order. Ctrl-C starts no further step
and stops the tools of every running one; as for a single interrupted step, they stay `ongoing`
and the next `ecc run` resumes them (`ecc process cancel` instead records them `incomplete`).
In terminal progress, every started step prints a header
(`> step (tool)`) and every finished step a completion line (`✓ step (tool) runtime`), so the
lines of sibling steps interleave.

`flow status` is read-only. It shows the preset's steps as a table — checkbox, stage `#`, step,
tool, `After`, `Gives` and tags — followed by errors and warnings. `--enable`/`--disable` and
`--insert`/`--remove lec@STEP` try a selection without writing `ecc.toml`. It exits 1 when an enabled step lacks required design
data or an entry input is missing from `ecc.toml` (`step_input_missing: pre_floorplan requires
design.netlist`).

- `#` is the stage. Steps that share a number can run in parallel: they get letter suffixes
  (`13a`…`13e`), a bracket (`┐ │ ┘`) and a legend line under the table. Parallel execution is what
  the engine *may* do, not a promise. Stages are computed from the enabled steps only, the
  way a fresh run groups them, so toggling a step renumbers the stages after it and a disabled step
  has an empty `#` (inside a stage its row keeps the bracket line). `position` is the stable index
  in the chain. Identify steps by name, not by number (`--enable`/`--disable`,
  `ecc run --from/--only`). The legend states the project's `max_parallel_steps`: `┐…┘ same number
  = can run in parallel, up to N at once`, or, when it is 1, `┐…┘ same number = independent steps;
  run one at a time (max_parallel_steps = 1)`. The stage labels and brackets show either way.
- `After` names the enabled steps a step takes design data from, nearest first. Optional inputs are
  dimmed; a need that no enabled step provides is shown as `(name)`, e.g. `(rtl)`. A producer is
  left out when another listed step already passes on everything this step takes from it (`sta`
  lists `rcx`, which follows `filler`, but not `filler`). An inserted LEC lists the step whose
  netlist it checks first (`lec@cts`: `CTS, Synthesis`).
- `Gives` lists what the step provides. The tag `check` marks a checker that provides nothing: it
  only reports; `inserted` marks an inserted LEC. `optional` and `target` are as before.

`--json` emits one `flow_status` summary (`flow`, `status` ok|warning|error, `enabled_count`,
`step_count`, `skip_steps`, `insert_steps`, `max_parallel_steps`), one `flow_step` per step (`position`, `step`, `tool`, `enabled`,
`optional`, `target`, `requires`, `uses`, `provides`, `stage`, `slot`, `label`, `parallel_with`,
`after`, `needs`, `check`, `inserted`), plus `flow_violation` (`severity`, `step`, `missing`, `fixes`,
`reason`) and `flow_input` (`severity`, `step`, `reason`) records. `stage` is the number (`null` for a disabled step), `slot`
the letter (empty when the step is alone), `label` their concatenation, `parallel_with` the other
steps of the stage, and `needs` maps each required or used capability to its producer step
(`null` when no enabled step provides it).

Text output piped to a file or another program is not folded to a terminal width; each
cell stays on one line.

```console
$ ecc flow status
rtl2gds · 21 of 22 steps enabled
     #      Step                 Tool           After                         Gives
───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  ...
[✔]  11     route                ecc            Timing optimization, CTS      routed
[✔]  12     filler               ecc            route                         filled
[✔]  13a ┐  lvs                  ecc            filler                                                 check
[✔]  13b │  drc                  ecc            filler                                                 check
[✔]  13c │  antenna_check         ecc            filler                                                 check
[✔]  13d │  post_route_lec         kepler_formal  filler, Synthesis                                      check · optional
[✔]  13e ┘  RCX                  ecc            filler                        parasitics
[✔]  14a ┐  sta                  ecc            RCX, CTS                                               check
  ...
┐…┘ same number = can run in parallel, up to 4 at once
✔ every enabled step has the design data it requires

$ ecc flow status --disable legalization --disable TimingOpt     # exit 1
  ...
✖ error: route requires legal; enable Timing optimization or legalization
```

`flow edit` without flags opens an interactive checkbox list in the terminal (it needs a TTY
that can redraw, so not `TERM=dumb`, and text output; otherwise it fails with
`flow_edit_requires_terminal`): `↑/↓` or `j/k` move, `space` toggles (on an inserted LEC it
removes it), `i` inserts an LEC after the step under the cursor, `←/→` (or `-`/`+`)
lower and raise `max_parallel_steps` from anywhere in the list, `enter` saves, `q`/`esc`
cancels. The value stays between 1 and the larger of 4, the biggest stage of the current view
and the value the editor started with. The legend redraws with it; when no stage has parallel
steps, a line under the table shows it instead. Every toggle is re-checked live, a selection with errors cannot be saved,
and the final step is shown as `target` and cannot be unchecked (a policy that skips it, such
as `skip_steps = ["synthesis"]` with `syn_sta`, is edited with it checked). With
`--enable`/`--disable`/`--insert`/`--remove`/`--max-parallel-steps N` (N >= 1) it applies the changes without the list; an invalid selection is reported before anything
else. The value changes only when asked to: `--disable CTS --yes` writes the project's current value. Before writing, `flow edit` shows the new selection and its warnings and asks to
confirm: `y` writes, `n`/`enter`/`q` keep `ecc.toml` unchanged. `--yes` writes without
asking; without a terminal, these flags need `--yes` (otherwise
`flow_edit_requires_confirmation`). It writes `ecc.toml` `[flow]` `preset`, `lec_engine`,
`skip_steps` and `max_parallel_steps` explicitly (defaults included, comments preserved) so the file alone states the
selection, plus `insert_steps` when an LEC is inserted (the key is removed when none is). The
`flow_edit` record lists `enabled`/`disabled` steps and `inserted`/`removed` LECs. It then reports warnings: `flow_step_degraded`, `flow_input_missing`,
`workspace_flow_mismatch` (an existing workspace whose ledger the new selection contradicts;
rerun it with `ecc run --workspace <id> --overwrite`, or run the selection in a new
workspace with `ecc run --workspace <new id>`. `ecc workspace fork` does not apply it: a
fork keeps its source's steps), and `skip_steps_shadowed` when `project.json`
declares a different policy. `flow edit` edits the steps of the `ecc.toml` `[flow]` preset;
without one (for example a workspace ranged only in `project.json`, which `flow status` still
shows) it fails with `flow_target_missing`.

```console
$ ecc flow edit --disable CTS --enable diff_opt --yes
✔ wrote [flow] to /tmp/gcd/ecc.toml
  preset = rtl2gds · lec_engine = kepler_formal
  skip_steps = CTS
  max_parallel_steps = 4
  enabled: diff_opt
  disabled: CTS
! warning: route runs with degraded results without clock_tree; enable CTS
...                                   # likewise for sta, power_analysis, Harden
```

## 9. param — parameter management

```bash
ecc param list                      # concise list: legacy parameters and explicit direct overrides
ecc param list --step cts           # list the reviewed schemas for one step
ecc param list --all                # list the complete schema registry
ecc param show KEY                  # show one parameter (value/default/source/type/range/mapping)
ecc param show KEY --json           # inspect firstAffected and support
ecc param set KEY VALUE             # write into ecc.toml (comments and formatting preserved)
ecc param unset KEY                 # remove the override, restoring the default
ecc param diff                      # show only parameters that differ from their defaults
ecc param apply [--set KEY=VALUE...] [--unset KEY...]   # atomic batch of set/unset edits
ecc param edit [--workspace NAME] [--step STEP]        # edit in the terminal, applied as one batch
ecc param set KEY VALUE --workspace NAME   # workspace-local override; ecc.toml is not touched
```

`list`, `show`, and `diff` also accept `--json` for a record-array view. `param apply` batches
several `set`/`unset` edits — project scope by default, or one workspace with `--workspace NAME` —
so the whole batch lands in one atomic update and one invalidation; a mid-batch validation
failure writes nothing. In the workspace scope `--step STEP` additionally restricts the batch to
parameters configurable at that step (`parameter_not_applicable` otherwise) and qualifies unqualified
step-scoped keys with that step (`--step placement --set place.target_density=0.7`), and
`--expected-revision`/`--command-id`/`--no-wait` carry the automation contract (§5.1).

Use `ecc param apply --workspace NAME --step STEP --set KEY=VALUE --commit-step-output`
when the published output already reflects the edit. The selected step must have succeeded
and be the earliest step affected by the batch. ECC keeps its output current and marks
only downstream steps pending.

`param edit` is the interactive form of `param apply`, for the project (`ecc.toml`) or, with
`--workspace NAME`, one workspace. It lists the parameter groups (with how many each holds,
overrides, and pending edits), then a group's parameters with their value, their base value
(the default, or the workspace's value before its own override), and their type and range;
`--step STEP` opens one step's group directly. Enter edits a value, which is checked as
`--set` would parse it; `u` resets an override to its base (or drops a pending edit); `/`
filters by name; `←`/esc goes back to the groups; `s` saves. The pending changes are shown
as `current → new` and applied only on `y`, through `param apply`, so they validate, write and
invalidate steps exactly as the batch command does. A workspace offers only the parameters it
can change in place (not `pdk.*`, and only for steps in its flow). Without a terminal it fails
with `param_edit_requires_terminal`; scripts and agents use `param apply`.

Common options: `--project DIR`, `--plain`. `list`, `show`, `set`, `unset`, and `diff` also accept `--workspace NAME`. With the selector, the value is written to that workspace's `home/params.toml` (not `ecc.toml`), its generated step configuration is refreshed, and the owning step plus its suffix are marked for re-run (for a workspace-wide parameter, from the earliest flow step that reads any of its target configs); a later `ecc run --workspace NAME` continues from that step. Workspace-local values are recorded in `workspace_param_overrides` with the pre-edit `baseline` — `param diff --workspace NAME` compares against that baseline and `param unset KEY --workspace NAME` restores it. Only reviewed parameters from `ecc param list --all` can be set locally, a step-scoped value's step must exist in the workspace's persisted flow (otherwise `unknown_flow_step` — e.g. `placement:place.target_density` on a synthesis-only workspace), and `pdk.*` path fields still require changing `ecc.toml` plus `ecc workspace refresh`:

```console
$ ecc param set design.frequency_mhz 150 --workspace default --plain
param=design.frequency_mhz value=150.0 status=set source=workspace workspace=default from_step=Synthesis invalidated_steps="[\"Synthesis\"]"

$ ecc param list --workspace default      # workspace scope: only local overrides
    design.frequency_mhz           150.0  (workspace)

$ ecc param show design.frequency_mhz --workspace default
  design.frequency_mhz
    value          150.0
    source         workspace

$ ecc param diff --workspace default --plain
param=design.frequency_mhz value=150.0 baseline=100.0 source=workspace workspace=default

$ ecc param unset design.frequency_mhz --workspace default --plain
param=design.frequency_mhz value=100.0 status=unset source=workspace workspace=default from_step=Synthesis invalidated_steps="[\"Synthesis\"]"
```

```console
$ ecc param list
  design
    design.frequency_mhz           100.0  (ecc.toml)
  floorplan
    floorplan.core_util            0.4
    floorplan.core_margin          [2, 2]
    floorplan.aspect_ratio         1.0
  cts
    cts.max_fanout                 32
  place
    place.target_density           0.4
    place.stop_overflow          0.1
    place.cell_padding_sites           1
    place.routability_opt_flag          1
  route
    route.bottom_layer             MET2
    route.top_layer                MET5
  sta
    sta.max_paths                  1000

$ ecc param set placement:place.target_density 0.65
  set placement:place.target_density = 0.65 (ecc.toml)

$ ecc param set place.target_density 0.65     # step-scoped parameters need their step
[error]
  parameter_step_required place.target_density is set per step; name one of: placement
  param: place.target_density
rc=1

$ ecc param set cts.skew_bound 0.05
  set cts.skew_bound = 0.05 (ecc.toml)

$ ecc param set pdk.tech prtech/techLEF/N551P6M_ecos.lef
  set pdk.tech = prtech/techLEF/N551P6M_ecos.lef (ecc.toml)

$ ecc param diff
  placement:place.target_density 0.65 (was 0.4, ecc.toml)

$ ecc param show placement:place.target_density
  placement:place.target_density
    value          0.65
    default        0.4
    source         ecc.toml
    type           float
    applies        placement
    config target  dreamplace:target_density
    description    Target placement density
    range          [0.1, 1.0]
    ...

$ ecc param set route.top_layer MET9     # invalid value
[error]
  invalid_value value 'MET9' not in allowed choices ('MET2', 'MET3', 'MET4', 'MET5', 'MET6') for route.top_layer
  param: route.top_layer
rc=1
```

`set` maintains the corresponding group table at the end of `ecc.toml`; `unset` cleans it up:

```toml
[params.step.placement.place]
target_density = 0.65

[params.floorplan.die_builder]
mode = "die_size"

[pdk.overrides]
tech = "prtech/techLEF/N551P6M_ecos.lef"
```

`ecc param show KEY --json` and `ecc param list --all --json` return `firstAffected` and `support`. The first identifies the earliest affected step in the selected flow. The second records native support evidence and tuning eligibility. A registered parameter may still go unused by the tool. See [project tuning](project-tuning.en.md).

The 13 legacy semantic parameters retain their names and behavior. Every reviewed static tool-template field is supplied by a per-step `config_params/*.py` schema. Use `ecc param list --step <step>` or `ecc param list --all` for the version-specific complete list and types. List and object values use JSON literals, for example `ecc param set cts.routing_layer '[4, 5]'`.

Legacy semantic parameters:

| Parameter | Type | Default | Constraint | Effective step |
|---|---|---|---|---|
| `design.frequency_mhz` | float | 100.0 | [1e-6, 10000] MHz | synthesis |
| `floorplan.core_util` | float | 0.4 | [0.01, 1.0] | floorplan |
| `floorplan.core_margin` | list[float] | [2, 2] (sg13g2: [17.5, 17.5]) | — | floorplan |
| `floorplan.aspect_ratio` | float | 1.0 | [0.1, 10.0] | floorplan |
| `cts.max_fanout` | int | 32 | [1, 200] | cts |
| `place.target_density` | float | 0.4 | [0.1, 1.0] | placement |
| `place.stop_overflow` | float | 0.1 | [0.0, 1.0] | placement |
| `place.cell_padding_sites` | int (sites) | 1 | [0, 64] | placement |
| `place.routability_opt_flag` | int | 1 | {0, 1} | placement |
| `route.bottom_layer` | str | MET2 | MET1–MET5 | routing |
| `route.top_layer` | str | MET5 | MET2–MET6 | routing |
| `sta.max_paths` | int | 1000 | [1, 100000] | sta |

Priority: CLI `--set` > `ecc.toml` `[params.*]` > template defaults. `pdk.*` path parameters write to `[pdk.overrides]`: `pdk.tech`, `pdk.lefs`, `pdk.libs`, `pdk.gds`, and `pdk.mapping_file` resolve relative to `pdk.root`, while `pdk.sdc` and `pdk.spef` resolve relative to the project directory; all are file-validated.

### IO-to-core power connections

For a pad-based top, enable the dedicated connection from IO power pins to the
core mesh through the normal parameter interface:

```bash
ecc param set floorplan.pdn_generator.io_core_connect \
  '{"enable":true,"fail_on_unresolved":true}' --project /path/to/project
```

This JSON object is forwarded to both floorplan stages. Omitted `nets` use the
core POWER/GROUND pair; omitted `pin_layers` use the configured stripe layers.
Select `core_power_net` and `core_ground_net` explicitly for multiple supply
domains. Do not add independent IO supplies to the core connection list.
The feature is disabled by default. With `fail_on_unresolved`, iFP reports a
connection failure instead of leaving unresolved ports unnoticed. Check the
physical LVS report too: correct IO filler geometry and continuous rings are
still required. For an existing workspace, also pass `--workspace NAME` and
rerun the affected floorplan and downstream steps.

## 9.5. macro — manual macro placement

```bash
ecc macro set INSTANCE --x X --y Y --orient ORIENT [--project DIR] [--workspace NAME] [--plain]
ecc macro remove INSTANCE [--project DIR] [--workspace NAME] [--plain]
ecc macro import PATH [--project DIR] [--workspace NAME] [--commit-step-output] [--expected-revision N] [--command-id TEXT] [--no-wait] [--plain]
ecc macro show [--project DIR] [--workspace NAME] [--plain]
```

With `ecc macro import PATH --workspace NAME --commit-step-output`, the imported placements
replace the output of a successful `macro_placement` step. ECC checks the generated Tcl against the
placements and marks only downstream steps pending when the placements change.

ECC owns `macro_placement` (`04_macro_placement_ecc/` with `lec@synthesis` inserted). The default `macro.engine = "ifp"` runs native C++ iFP on the CPU for analytical, DRC-aware placement of hard macros such as SRAMs. This step requires neither a GPU nor DreamPlace. To select DreamPlace, run `ecc param set macro.engine dreamplace --workspace default` or set `macro.engine = "dreamplace"` under `[params]` in `ecc.toml`. Later steps such as standard-cell placement use DreamPlace.

A non-empty `macro.placements` list from `ecc macro`, Chip Viewer, or `ecc.toml` bypasses both automatic engines. ECC loads and saves the design and preserves the generated `config/macro_location.tcl`. `post_floorplan` fixes the macros at the supplied positions in microns and uses the configured halo and blockage settings.

Supported orientations include `R0`, `R90`, `R180`, `R270`, `MX`, `MY`, `MX90`, `MY90`; setting the same instance again updates it in place. `import` parses a `placeInstance` handoff file (microns, R-notation; comments and `setInstancePlacementStatus` lines are skipped) and replaces `macro.placements` wholesale; an empty file clears the parameter, and a malformed statement fails the import without writing anything.

Both `ecc param` scopes apply:

- project (default): stored in `ecc.toml` `[params.macro]`, rendered into the Tcl on the next fresh workspace (`ecc run` / `--overwrite`) or `ecc workspace refresh`;
- `--workspace NAME`: written to that workspace's `home/params.toml`; by default the Tcl is regenerated immediately and `macro_placement` and its suffix are marked pending, so the next `ecc run --workspace NAME` resumes from `macro_placement`.

`ecc macro show --workspace NAME` additionally parses the current `config/macro_location.tcl` and reports `file_placements` plus `diverged` (whether the file disagrees with the parameter), which surfaces hand-edited files or an import that has not landed.

```console
$ ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
[status]
  param: macro.placements
  instance: u_ram0
  x: 10.0
  y: 20.5
  orientation: R0
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}]
  status: set
  source: ecc.toml

$ ecc macro set u_ram1 --x 150 --y 20.5 --orient MY
$ ecc macro show
[result]
  param: macro.placements
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}, {'instance': 'u_ram1', 'x': 150.0, 'y': 20.5, 'orientation': 'MY'}]
  source: ecc.toml

$ ecc macro remove u_ram1
[status]
  param: macro.placements
  instance: u_ram1
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}]
  status: removed
  source: ecc.toml
```

Adjusting macro positions on an existing workspace and re-running the affected segment:

```bash
ecc macro set u_ram0 --x 120.0 --y 80.0 --orient MY --workspace default
ecc run --workspace default                 # resumes from macro_placement; downstream steps re-run
ecc macro remove u_ram0 --workspace default # resume with the configured engine if the list is empty and manual placement is optional
```

Importing an existing `macro_location.tcl` (for example from another project or a Chip Viewer manual-placement export) as the manual placements:

```bash
ecc macro import /path/to/macro_location.tcl --workspace default
ecc macro show --workspace default          # file_placements matches placements and diverged is False
ecc run --workspace default                 # post_floorplan fixes the macros from the manual handoff
```

Instance names must exist in the design and every hard macro must be listed — `post_floorplan` fails with the missing instance names otherwise. `macro_location.tcl` is a generated file and hand-editing it is unsupported (re-running `macro_placement` without the parameter regenerates it). See [floorplan-flow.en.md](floorplan-flow.en.md) for the handoff format and staged-floorplan details, and the [Configuration Reference §1.5](ecc-config-ref.en.md) for the parameter.

## 10. pdk — PDK path configuration

For ICS55, use the managed 9T installation or a populated checkout of the
mainline v2 PDK. If present, `VERSION` must contain `ics55-v2`.

A project uses `[pdk] root` in `ecc.toml` first. When the field is empty or
absent, ECC reads `ECC_PDK_ROOT` followed by `CHIPCOMPILER_ICS55_PDK_ROOT`.
The first nonempty variable wins. If it points to an invalid directory,
correct or unset it. Outside a project, `ecc pdk show` and `ecc pdk verify`
use these variables directly. Without a selected root, both commands report
`pdk_root_unavailable` and exit 1.

`ecc pdk set-root DIR` saves the absolute path of an existing directory in
`ecc.toml` and reports any missing content. `ecc pdk unset` removes the
project setting so subsequent commands use the environment again. Both
commands update the project record when `project.json` exists. Existing
workspaces keep the path saved at creation.

The four subcommands below accept `--project DIR` and `--plain`. Both `show`
and `verify` also accept `--json`.

```bash
ecc pdk set-root ~/pdk/icsprout55-pdk   # wire in a ready PDK checkout
ecc pdk show                             # selected root, source and contents check
ecc pdk show --json                      # same, as a JSON record array
ecc pdk verify                           # verify the resolved PDK contents without changing configuration
ecc pdk verify --root ./pdk --pdk ics55 --json
ecc pdk unset                            # return to environment selection
ecc pdk set-root /bad/path               # -> [error] invalid_pdk_path (not a directory)
```

After selecting a root, `show` reports the contents check and can exit 0
even for an incomplete installation. Use `verify` in CI. It exits 1 on a
failed check and requires the `standard` profile by default for ICS55.
Inside a project, `ecc pdk verify` also checks resources needed by the flow.

`ecc pdk verify --root DIR` checks that directory independently of the
project and its overrides, leaving the project unchanged. With `--root` or
outside a project, ECC infers the family unless you specify one. It selects
`sg13g2` if `libs.ref/sg13g2_stdcell/` exists under the chosen root and
`ics55` otherwise. The CLI requires a root before it can infer the family.

```console
$ ecc pdk set-root ~/pdk/icsprout55-pdk
[status]
  pdk: set-root
  status: set
  path: /home/user/pdk/icsprout55-pdk
  config: ecc.toml
  check: ecc check
```

Use `ecc pdk set-root` for the root directory. For individual paths,
`ecc param set KEY VALUE` writes `pdk.tech`, `pdk.lefs`, `pdk.libs`, `pdk.gds`,
`pdk.mapping_file`, `pdk.sdc` or `pdk.spef` to `[pdk.overrides]`.

`ecc pdk inspect [--pdk NAME] [--json]` reads geometry and mapping references from the active PDK.

## 11. signoff — signoff package

`ecc signoff export` requires a ready Harden signoff package. `ecc signoff inspect` can assess a partially completed workspace. Both subcommands accept `--project DIR` and an optional managed `--workspace NAME`, plus `--plain`.

### 11.1 inspect — readiness review

```bash
ecc signoff inspect [--project DIR] [--workspace NAME] [--plain|--json]
```

Refreshes completed-step analysis and `home/checklist.json`, then prints the signoff package readiness status (`ready / attention / blocked`), the seven groups (initial/config/harden/final_design/sta/spef/reports), and the risk list. **blocked still exits with rc=0** (inspection is advisory; the gate lives in export):

```console
$ ecc signoff inspect --workspace default
[signoff]
  status    : blocked
  workspace : default
  export    : ecc signoff export -o <path>
  report    : ecc report summary

  groups:
    initial        ready      (2/2)
    config         ready      (3/3)
    harden         blocked    (1/3)
    sta            blocked    (3/6)
    ...

  risks:
    [blocked] Harden signoff requirements block export
              Current-output analysis refresh failed: ...
```

### 11.2 check — read-only quality gates

```bash
ecc signoff check [--profile rtl2gds] [--project DIR] [--workspace NAME] [--plain]
ecc signoff check --json
```

`check` is read-only: it does not refresh analysis, launch EDA, or modify the workspace.
It evaluates the saved flow, QoR, checklist, and DRC/LVS/STA evidence and reports each
gate as `pass`, `fail`, or `unknown`. Missing evidence never becomes a pass. The overall
status is `pass` only when every required gate passes, `fail` when any required gate fails, and `unknown`
otherwise. The initial `rtl2gds` profile contains `flow_complete`, `qor_available`,
`checklist_ready`, `drc_clean`, `lvs_clean`, `sta_setup_clean`, and `sta_hold_clean`.

With `--json`, the command returns a record array whose gate records use the stable contract
`gate`, `required`, `status`, `reason`, `source`, `failed_items`, `violation_count`, `stale`,
and `provisional`. Artifact gates may additionally include `bytes` and `sha256`. The
`physical_signoff` profile additionally checks `lec_proven`,
`final_gds_available`, and `final_netlist_available`:

```bash
ecc signoff check --profile physical_signoff --json
```

`lec_proven` uses `lec_result_status()` to recheck the saved `post_route_lec` proof against
both inputs selected by the flow. Paths are relative to the proof workspace unless absolute.
Both paths, byte sizes and SHA-256 digests must match. Missing identities or changed or
missing inputs fail the gate (`lec_stale`, `stale=true`, exit `6`). An inherited proof must
also match the current physical netlist and any local golden by content. A missing or
ambiguous proof returns `unknown`. The separate artifact gates check for nonempty Harden
GDS and gate netlist files; availability alone does not prove equivalence.
When LEC is not required (for example, the nearest declaration is `Skipped`), `lec_proven`
reports `unknown` with `reason=lec_not_required` and `required=false`. The final filler
netlist is still checked without reading an older proof.

This is an assessment of saved evidence, not tapeout approval. The physical profile marks QoR and checklist as
informational (`required=false`); missing QoR alone does not block its physical gate result.
Unknown profiles return `unknown_signoff_profile`; argument errors use exit code 2.

### 11.3 export — export the signoff package tar.gz (gated)

```bash
ecc signoff export -o <path>.tar.gz [--include-debug] [--additional-files -] [--project DIR] [--workspace NAME] [--plain]
```

`--additional-files -` reads a tar stream from stdin and embeds its regular files into the
archive next to the collected deliverables (relative POSIX paths only; at most 256 entries,
16 MiB per file, 64 MiB total — this is the channel ECOS Studio uses for user-selected extra
files). A path that the collected package already uses — a deliverable, `manifest.json`, or
any other packaged file — is refused with `invalid_additional_files`: additional files are
added to the package and never replace its contents. The command also accepts the automation flags `--expected-revision` and `--no-wait`
(§5.1).

For an existing workspace, for example:

```bash
ecc signoff export --project /path/to/gcd --workspace default -o /path/to/gcd_signoff_package.tar.gz
```

Same source as the GUI's "export signoff package": refreshes analysis → collects every deliverable under initial/config/harden/final → atomically writes `<design>_signoff_package.tar.gz`. When readiness is insufficient the export is refused (no partial archive is produced):

```console
$ ecc signoff export -o gcd.tar.gz --project gcd
[error]
  signoff_incomplete signoff package is incomplete: quality.drc.clean, artifact.lvs.report, ...
  inspect: ecc signoff inspect
rc=1

$ ecc signoff export -o gcd.tar.gz --project gcd     # once ready
[export]
  signoff: export
  status: exported
  path: /abs/path/gcd.tar.gz
```

### 11.5 Reproducible evidence export, sweeps, and diagnosis

Command contracts for `reproducible` and `diagnose`:

| Command | Required | Optional | Purpose |
|---|---|---|---|
| `ecc reproducible export` | `--output PATH` | `--project DIR`, `--workspace NAME` | export a read-only evidence tar.gz for a workspace; prints JSON |
| `ecc reproducible inspect` | `--package PATH` | `--files`, `--type all\|rtl\|config\|flow\|checklist\|signoff`, `--json` | offline package inspection with file-type filtering; prints JSON |
| `ecc reproducible verify` | `--package PATH` | `--json` | verify package schema, SHA-256 checksums, and fingerprints; prints JSON |
| `ecc reproducible report` | `--package PATH` | `--json` | summarize files, fingerprints, inputs, runtime, and verification status; text by default, JSON with `--json` |
| `ecc diagnose run` | — | `--project DIR`, `--workspace NAME` (default `default`), `--json` | one command combining flow, checklist, QoR, missing artifacts, and recovery suggestions; text by default |

The experiment groups do not provide `--plain`. Commands that emit JSON directly still expose the flags shown above; for `sweep show` and `reproducible inspect/verify`, `--json` is accepted but the payload is JSON either way. Real output examples:

```console
$ ecc reproducible export --workspace trial --output evidence.tar.gz
{
  "file_count": 19,
  "package": "/path/to/evidence.tar.gz",
  "status": "success"
}

$ ecc reproducible verify --package evidence.tar.gz
{"errors": [], "package": "/path/to/evidence.tar.gz", "status": "pass"}

$ ecc diagnose run --workspace trial --json
{
  "checklist": {"blocked_count": 27, "blocked_items": ["artifact.synthesis.netlist", "..."], "status": "blocked"},
  "errors": [],
  "flow": {"failed_steps": [], "status": "unstart"},
  "missing_artifacts": [],
  "next_actions": [
    "ecc report checklist --project /path/to/project --workspace trial",
    "ecc run --project /path/to/project --workspace trial --resume"
  ],
  "project": "/path/to/project",
  "qor": {"available": false, "score": "unknown"},
  "status": "blocked",
  "workspace": "/path/to/project/trial"
}
rc=6                        # failed or blocked diagnostics exit 6 (see the §1 exit-code table)
```

Create a deterministic parameter sweep. Repeated `--param` options define the Cartesian product; candidates are recorded under `experiments/<name>/` and do not modify the project manifest or baseline workspace. The full sweep/explore reference — plan and results schemas, execution isolation, and ranking rules — is documented in the [Sweep Reference](ecc-sweep-ref.en.md):

```bash
ecc sweep create --project /path/to/project --name density --param floorplan.core_util=0.60,0.65 --param cts.skew_bound=0.08,0.10
ecc sweep list --project /path/to/project                  # JSON array of existing sweep names
ecc sweep show --project /path/to/project --name density    # the sweep plan (sweep.json)
ecc sweep run --project /path/to/project --name density [--max-candidates N]
ecc sweep compare --project /path/to/project --name density # candidate | flow | steps | checklist | violations | qor | exit | parameters
ecc explore rank --project /path/to/project --name density
ecc explore promote --project /path/to/project --name density --candidate candidate_0002
```

`--max-candidates N` bounds `sweep run` to the first N candidates of the plan (useful for a
smoke pass over a large product). `sweep run` is resumable: a candidate with one of the four
recorded statuses and an existing workspace is reused without re-running or recollecting
evidence. `sweep show` and `explore rank` print JSON directly; `sweep compare` prints a human
table by default and switches to JSON with `--json`. Rows sort passed-first and by descending
QoR score. Candidate-mode `explore promote` writes `experiments/<name>/winner.json` after
checking only the cached row and its `passed` status; it does not revalidate current evidence.
Use `explore promote --pareto --objective ...` to revalidate the current full flow, checklist,
signoff, metric registry, parameters, and snapshot before exporting the front. Pareto mode
always writes `pareto.json` on a successful export, writes `winner.json` only for an explicit
`--candidate` or `--weights` selection, and exits `7` when there is no verified front.

The first implementation is deterministic and evidence-oriented. It does not provide automatic optimization, distributed scheduling, multi-SDC, or automatic replacement of a baseline.

Reproducible exports include the ECC runtime version, an aggregate file fingerprint,
and fingerprints for project configuration (`inputs`) and for the design inputs the
workspace was created from (`design_inputs`: the RTL and timing files under its `origin/`,
which are fingerprinted but not packed). Sweep plans include a
stable `plan_fingerprint` so two parameter plans can be compared independently of
creation time.

`ecc reproducible verify` audits the package schema, manifest entry types and duplicate paths,
archive file sizes, SHA-256 checksums, aggregate file fingerprint, input fingerprints, and
unsafe archive paths. Manifest or evidence tampering returns exit code `6`.

The reproducible manifest also records ECC, ECC-Tools, DreamPlace, Yosys, Sizer,
KLayout, and PDK identity/presence metadata so an evidence package can be compared
across environments.

A reproducible package can be copied to another directory and verified there; `inspect` and
`verify` use the package manifest and do not require the original project path to be present.

Offline package inspection is available without the original workspace:

```bash
ecc reproducible inspect --package evidence.tar.gz --files --json
ecc reproducible report --package evidence.tar.gz --json
```

The report summarizes package files, fingerprints, inputs, runtime metadata, and verification status.

Offline reports also support readable text output and file filtering:

```bash
ecc reproducible report --package evidence.tar.gz
ecc reproducible inspect --package evidence.tar.gz --files --type checklist --json
```

Supported file types are `all`, `rtl`, `config`, `flow`, `checklist`, and `signoff`.

The offline report also summarizes flow status, checklist status, QoR, and checker violation
count from evidence files. Missing or legacy evidence is reported as `unknown`.

Offline summary fields include evidence `sources` and `reasons` (`ok`, `missing`, or `invalid`),
while the value remains `unknown` when the evidence cannot be rated.

CI design-matrix legs run a lightweight packaged CLI smoke after the product flow. The smoke
uses an isolated temporary evidence workspace and checks reproducible export, verify, report,
and sweep-plan creation without running a second full EDA flow.

The CI packaged smoke can optionally consume the E2E output directory. When a real
`home/flow.json` is found, it additionally validates `status`, reproducible export,
and verification against that real workspace; otherwise it keeps the isolated contract smoke.

Verify sweep integrity before comparing or promoting candidates:

```bash
ecc sweep verify --project /path/to/project --name density_test
```

The command checks only the plan fingerprint, unique result membership, candidate-parameter
equality, workspace-directory existence, and missing results. It returns exit code `6` on
integrity errors. It does not audit step states, QoR validity, signoff, checklist contents,
or result field types. Candidate-mode `explore promote` likewise trusts the cached row;
Pareto promotion is the mode that revalidates current evidence and excludes stale candidates.

Export ranked sweep results for CI artifacts, GUI, or spreadsheets:

```bash
ecc explore export --project /path/to/project --name density_test --format csv --output density.csv
ecc explore export --project /path/to/project --name density_test --format markdown
```

Supported formats are `json`, `csv`, and `markdown`. Without `--output`, the content goes to
stdout. With `--output`, the file is written and stdout contains a one-line JSON status with
`status`, `format`, and the resolved output path.

Packaged CI smoke also verifies sweep result integrity and exports ranked results as JSON, CSV,
and Markdown. The files are uploaded under the design's `cli-contract` evidence directory.

Diagnose a workspace in one command:

```bash
ecc diagnose run --project /path/to/project --workspace ws_0012 --json
```

The result combines flow state, failed steps, blocked checklist items, QoR availability,
missing artifacts, and suggested recovery commands. Failed or blocked diagnostics return exit code `6`.

When the packaged CLI smoke receives an E2E output directory and finds a real workspace, it also
runs `diagnose run`, `report step`, `report project`, and `signoff check`. Their JSON evidence is
written under the design's `cli-contract` artifact directory as `diagnose.json`,
`report-step.json`, `report-project.json`, and `signoff.json`. Signoff quality failures may return
`6` or `7` and are preserved as evidence; invalid CLI usage still fails the smoke.
The isolated packaged smoke also creates deterministic candidate evidence and exercises
`sweep verify` plus `explore export` in JSON, CSV, and Markdown formats without launching a second
EDA flow.

Resuming `sweep run` reuses cached rows without recollecting step states, checklists, or QoR.
`qor_score` is the first `qor_score`/`score`/`ppa_score` number found in any workspace JSON
file. Signoff exit `7` is not itself a failure; the recorded status follows the step/status
rules in the [Sweep Reference](ecc-sweep-ref.en.md#7-results-contract-resultsjson).
Packaged smoke compares complete exports against the compare matrix and rejects malformed
fields and promotion of blocked/failed/unknown candidates. A real E2E workspace is also
collected through an isolated cached `sweep run` candidate, checking step states, overall QoR
and signoff exit codes. It writes `real-sweep-verify.json` and `real-sweep-results.json`
while keeping the original workspace read-only.

Diagnostics and offline evidence summaries derive flow status from step `state`, read checklist
`checklist/state/blocked/policy` fields, and use QoR `scalar_summary.score`. Legacy simplified
formats remain supported. The signoff QoR gate uses the same score reader. Missing, unrated,
or invalid scores are unavailable; corrupt checklists are never diagnosed as passed. Flow
completion and blocked checklist results are reported separately.

## 12. report — design summary, QoR score, checklist, step evidence and project tuning

```bash
ecc report summary    [-o PATH] [--project DIR] [--workspace NAME] [--plain]
ecc report qor [--compare BASELINE] [-o PATH] [--project DIR] [--workspace NAME] [--plain|--json]
ecc report tuning [--project DIR] [--workspace ID] [--compare ID] [--plain|--json]
ecc report checklist  [-o PATH] [same selector and output options]
ecc report step       [STEP] [--section feature|analysis|checklist|outputs]... [same selector and output options]
ecc report snapshot --output PATH [--project DIR] [--workspace NAME] [--plain|--json]
ecc report project [--project DIR] [--plain|--json]
```

### 12.1 summary — text design summary

Generates a design summary with the same layout as the GUI's "export report (text)" (8 sections: physical / timing / clock / multi-corner / routing / power / verification / execution cost), by default written to `<workspace>/signoff/<design>_design_summary.txt`. The report does not require a completed flow; it summarizes whatever has run so far.

```console
$ ecc report summary --project gcd
[status]
  report: summary
  status: written
  path: /path/gcd/default/signoff/gcd_design_summary.txt
  design: gcd
  bytes: 3789
  view: cat /path/.../gcd_design_summary.txt
```

Report excerpt (metrics without data show `—`; conditional rows collapse automatically):

```
===================  ECOS STUDIO — DESIGN SUMMARY REPORT  ====================
Design Name        : gcd
PDK / Node         : ics55
...
[ 2. TIMING CLOSURE & PERFORMANCE ]
  Target Clock Period                  5.0 ns              Target freq: 200.0 MHz
  Setup Slack (WNS / TNS)              -0.25 ns / -1.2 ns  VIOLATION
...
[ 8. FLOW EXECUTION COST ]
  Stage              Tool                  Runtime     Peak Mem  State
  Synth              yosys                     18s          512MB  Success
```

Notes: inspect/export refresh each step's analysis first (matching the GUI);
the report extracts the current state by default (the engine API
`generate_text_report(workspace, refresh_analysis=True)` requests a refresh).

### 12.2 qor — overall QoR score report

Runs the ECC-QoR V5 engine over the current workspace. It separates three questions: five physical-quality coordinates (`timing`, `interconnect`, `area`, `power`, `robustness`), blocking and advisory feasibility gates, and evidence completeness. ECOS Studio consumes the same versioned `home/qor_report.json`; it does not maintain a second scoring table.

The scalar score uses the selected `qor_profile` weights (balanced by default) and **renormalizes over dimensions that can actually be evaluated**. Thus the absence of both a power budget and a baseline makes `power` null without compressing the remaining score. A failed blocking gate forces score `0` / `FAIL`; an unexecuted gate stage or corrupt gate evidence produces `NOT_RATED` instead of a fabricated score. Initial bands are `GREEN >= 90`, `YELLOW >= 75`, `ORANGE >= 60`, and `RED < 60`. Weak dimensions or low coverage can lower the final band (§4 of the QoR reference). The text report is written to `<workspace>/signoff/<design>_qor_report.txt` by default. Illustrative abridged `--plain` output:

```console
$ ecc report qor --project gcd --plain
report=qor path=.../signoff/gcd_qor_report.txt bytes=... design=gcd \
  overall_score=97.99 qor_status=GREEN gate_status=PASS \
  dimensions="[{\"dimension\": \"timing\", \"score\": 100.0, \"state\": \"OPPORTUNITY\", \"features\": ...}, ...]" \
  view="cat .../gcd_qor_report.txt" status=written
```

The report contains the composite/profile, five-dimension breakdown, feasibility gates, evidence state, deterministic diagnoses, and prioritized intervention hypotheses. See the [ECC QoR Reference](ecc-qor-ref.en.md) for formulas, profiles, thresholds, and the JSON contract.

`ecc report qor --compare baseline --workspace trial --json` compares the current
workspace with a baseline name or path. The text report includes the differences
(current minus baseline). Read `[0].qor` for the full analysis, `[0].compare_verdict`
for the outcome and `[0].delta` for the comparison. By default the command also
refreshes `home/qor_report.json`. Use `-o PATH` to redirect the text and skip that refresh.

### 12.3 checklist — signoff checklist report

Reads `home/checklist.json` (the schema-v3 signoff checklist maintained by flow steps / `ecc signoff inspect`) and renders a status report: the overview (passed/blocked/attention/unavailable), **BLOCKED item details** (with failure reasons and evidence paths), ATTENTION items, and the full table. When the checklist does not exist it returns `checklist_unavailable`. By default written to `<workspace>/signoff/checklist_report.txt`.

Every design-building step (synthesis through filler, and harden) checks the files it hands on: synthesis its mapped netlist (`artifact.synthesis.netlist`), the place-and-route steps their output DEF and netlist (`artifact.<step>.def`, `artifact.<step>.verilog`), and harden its GDS/LEF/LIB. A missing or empty file blocks that step's checklist, so a step that failed or was cancelled names the output it did not produce.

```bash
ecc signoff inspect --project gcd    # refresh the checklist first (if not present yet)
ecc report checklist --project gcd
```

### 12.4 step — per-step feature / analysis / checklist report (read-only preview)

See the [Step metrics reference](ecc-step-metrics.en.md) for IDs, calculations, units and missing data by step.

Previews the **current step artifacts** of one workspace directly in the terminal. It writes no files and refreshes nothing (unlike `report qor/checklist` it does not load a Workspace or append a workspace log). This is the deep-dive counterpart of `ecc status`: `status` answers "where is the run", `report step` answers "what exactly happened in this step":

- Without arguments: an overview table of all steps (state, runtime, peak memory, metric count, quality, checklist status)
- With `STEP`: the step's three detail sections
  - `feature`: run facts from `feature/<Step>.step.json` (state/runtime/peak_memory/constraints) plus tool facts, and the grouped design stats from `feature/<Step>.db.json` (Design Layout / Statis / Instances)
  - `analysis`: every metric of `analysis/qor_metrics.json` (value/unit/category/role) plus the quality status and quality gates of `analysis/qor_summary.json` (e.g. `qor.drc.clean — drc_count=336 == 0`)
  - `checklist`: `<step>/checklist.json` (the v3 contract; falls back to `home/checklist.json` filtered by step when missing)
- `--section` may be repeated to select sections; a section whose artifacts are missing renders as `unavailable`

Step tokens follow `ecc log` (`synthesis/pre_floorplan/macro_placement/post_floorplan/placement/cts/...`); flow-internal names (`timing_optimization`) and directory-name variants (`timing_optimization`) are accepted too. An unknown token returns `unknown_step` with the list of valid tokens.

```console
$ ecc report step --workspace default
[report step]
  workspace : /tmp/gcd/default
  steps     : 17

  step                   tool         status    runtime  peak MB  metrics quality  checklist
  synthesis              yosys        success   0:0:17   1165.89  10      pass     ready
  lec@synthesis          kepler_formal success   0:0:1    0.164    -       -        ready
  pre_floorplan          ecc          success   0:0:1    97.516   -       -        ready
  macro_placement        ecc          success   0:0:5    97.516   -       -        ready
  post_floorplan         ecc          success   0:0:1    97.516   11      pass     ready
  ...
  drc                    ecc          success   0:0:3    42.0     12      blocked  blocked (1 blocked)

$ ecc report step Synthesis
[report step]
  step      : synthesis (Synthesis)
  tool      : yosys
  status    : success
  runtime   : 0:0:17, peak 1165.89 MB
  workspace : /tmp/gcd/default

  feature:
    run.peak_memory_mb                           1165.89
    run.runtime_seconds                          17.233
    run.state                                    Success
    ...

$ ecc report step drc --section analysis
  analysis:
    quality: blocked  (12 metrics, 0 missing)
    ...
    [BLOCK] qor.drc.clean — drc_count=336 == 0
```

#### Querying one step's outputs (`outputs`)

The DEF and Verilog outputs registered in the Engineering Snapshot can be queried explicitly:

```bash
ecc report step placement --workspace <workspace> --section outputs
ecc report step sta --workspace <workspace> --section outputs --json
```

The default report still shows only feature, analysis, and checklist, preserving the existing
behavior. `outputs` runs no tools, accepts only the current snapshot schema, does
not refresh the workspace, and does not scan directories; a missing or damaged index returns `unavailable` without generating
a new one.

- `exists` and `bytes` check the in-workspace file at query time; a cached `exists` is not trusted.
- `availability` is `available`, `missing`, or `outside_workspace`; external references are not touched on the filesystem.
- `validity` is `not_current` for a step that did not succeed; even a successful step is only `unknown` — file existence plus step success do not prove hash, corner, or input consistency.
- This release only queries DEF/Verilog outputs registered in the snapshot; it does not promise a complete GDS, log, or report listing.

### 12.5 snapshot — save a committed run snapshot

```bash
mkdir -p comparisons
ecc report snapshot --workspace default -o comparisons/before.json
ecc run --workspace default --only placement
ecc report snapshot --workspace default -o comparisons/after.json --json
ecc compare run --baseline comparisons/before.json --current comparisons/after.json
```

Saves the committed `home/engineering-snapshot.json` projection without loading or migrating
the workspace, refreshing its snapshot, running EDA, or copying artifact content.
`--output/-o` is required. Its parent directory must already exist, the destination must
be outside the source workspace, and existing files, directories, or symlinks are rejected.
Relative output paths are resolved against the current directory. Existing schema versions
2/3/4 and workspace revisions are preserved; the file size limit is 16 MiB.

Text, `--plain`, and `--json` return save metadata, not the snapshot body. JSON uses the
standard record array with `report=snapshot`, `status=written`, `path`, `source`, `bytes`,
`schema_version`, `workspace_id`, and `workspace_revision`. Read, destination, or write
failures return 1; argument errors return 2. Publication is atomic and never overwrites a
destination, with no non-atomic fallback. Temporary files are removed on failure.
Prefer saving while the workspace is idle; this command does not wait for EDA completion.

| Snapshot error | Code |
| --- | --- |
| Missing, invalid, oversized or mismatched snapshot | `snapshot_read_failed` |
| Destination inside the workspace, invalid parent or compressed output | `report_destination_invalid` |
| Destination already exists or another writer creates it first | `report_destination_exists` |
| I/O failure while saving the snapshot | `report_write_failed` |

### 12.6 compare run — compare two saved run snapshots

```bash
ecc compare run --baseline before.json --current after.json
ecc compare run --baseline before.json --current after.json --json
ecc compare run --baseline before.json --current after.json --plain
```

Both arguments are saved copies of `home/engineering-snapshot.json`, not run IDs or workspace
names. The command does not run EDA tools, load workspaces, generate reports or modify inputs.
Save a copy before and after a run while the workspace is idle; automatic run history is not provided.

The comparison includes flow records, metric deltas, saved QoR, parameters, checklist/signoff
and artifact indexes. Missing values are never replaced by zero; incompatible units produce no
delta. Metric polarity comes from the existing registry. Different constraints, flow definitions,
PDK metadata, workspaces or unknown polarity produce unknown trends. QoR score comparison requires
the same scoring engine and profile. Overall summarizes numeric metrics and QoR score only;
it is not a signoff or tapeout decision.

JSON uses the shared record-array contract with a `run_comparison` record containing
`baseline/current`, `summary`, `compatibility`, `steps`, `metrics`, `qor`, `parameter_changes`,
`configuration_changes`, `signoff`, `checklist`, `artifacts` and `warnings`.
Artifact IDs identify paths, not file contents: `content_comparison` is always unknown.
Matching indexes do not prove matching contents; saved metadata does not verify RTL/PDK/SDC contents.

A completed comparison returns 0, including regressed or unknown results. Invalid snapshots or
duplicate comparison keys return 1; argument errors return 2. Compressed JSON is not accepted;
the existing 16 MiB snapshot limit applies, and older schemas are not migrated.
Use `--json` for nested automation results; it cannot be combined with `--plain`.

A `snapshot_read_failed` error identifies the input by `role` and `path` and includes a
`reason`. A `snapshot_compare_failed` error explains why the saved data could not be
compared, for example because two metrics have the same comparison key.

### 12.7 project — workspace QoR / step / checker matrix

```bash
ecc report project --project /path/to/project
# Inside the project or one of its managed workspace roots:
ecc report project --json
ecc report project --plain
```

Lists all manifest-declared workspaces, including archived entries, in descending saved
QoR score order, with overall flow, manifest status and per-step/tool state columns.
For the current workspace state, read **Status** (`status`), as in `ecc workspace list`.
**Flow** (`flow_status`) shows the ledger aggregate. **Manifest**
(`manifest_status`) shows the legacy status stored in `project.json`. This field
can still read `not_started` after the flow finishes.

Ties retain manifest order. Real zero scores remain valid; missing, invalid, NOT_RATED
or stale scores come last without fabricated zeros or ranks. Columns form the union of
flow steps: absent steps show N/A; unreadable flows show unknown. This is a wide table;
use a wider terminal or JSON for automation.

QoR comes from `home/qor_report.json`, flow state from `home/flow.json`. Workspace identity
or flow-state mismatches invalidate a score for ranking. Running data is provisional.
Different profiles emit a comparability warning; numeric ordering is not a signoff decision.

A real first JSON record (excerpt; the `columns`/`workspaces` arrays expand in flow order):

```json
[
  {
    "report": "project",
    "schema_version": 1,
    "project": "/path/to/project",
    "design": "gcd",
    "status": "partial",
    "sort": "qor_score_descending_missing_last_manifest_order_ties",
    "columns": [
      {"step": "synthesis", "token": "synthesis", "tool": "yosys"},
      {"step": "pre_floorplan", "token": "pre_floorplan", "tool": "ecc"}
    ],
    "warnings": []
  }
]
```

Checker categories follow ECC metadata. DRC/LVS show explicit counts and clean/violated;
STA keeps setup and hold counts separate without summing across corners. Unfinished
checkers never reuse stale zero counts. `report project` shows only the saved LEC verdict
(`proven_saved`), without checking netlist content or inventing a count. Use `signoff check
--profile physical_signoff` to revalidate the proof. RCX/power_analysis without a supported
violation count show N/A. Execution success is separate from checker cleanliness.

No workspace loading, EDA execution, QoR/snapshot refresh or file writing occurs.
JSON uses the shared record array with `report=project` and `columns/workspaces/warnings`.
Plain mode emits related project_report, step_column, workspace, workspace_step,
checker_count and warning records. Workspace-local gaps retain the row and yield partial
status with exit 0; invalid project metadata returns 1; argument errors return 2.
`--workspace` is not accepted by this project-wide report.

### 12.8 tuning — project tuning

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --compare "$BASELINE" \
  --objective active_std_cell_area --objective sta_setup_wns --json
```

Use registered IDs in the same project. The default text and `--plain` show
measured PPA, supporting evidence and resource estimates. The alias
`ecc report quality` accepts the same options and preserves the output format.
In JSON, `[0].quality.tuning` gives the next action and its reasons.
`selection` holds at most one parameter change to preview. Older reports
without `tuning` provide reference information only.
`--set` previews a change without running EDA or applying parameters.
Check `support` and `firstAffected` with
`ecc param show KEY --project "$PROJECT" --workspace "$WORKSPACE" --json`.
A valid preview means the edit is legal. Clear the previous suggestion when
`tuning.selection=null`. Preview on the source workspace before forking a
separate trial from `parameters.preview.firstAffected`. To verify tool and
process identities, set `ECC_TUNING_VERIFY_INPUTS=1` before launching both
the baseline and trial.
Use `ecc report qor` for scoring and `ecc signoff` for signoff.
Repeat `--objective METRIC` up to three times, `--constraint` up to 16 times
(JSON with `metric`, `operator`, `value`, `unit`) and `--set KEY=VALUE` for up
to 16 distinct previews. `--history-limit` selects 1–64 other workspaces
(default 16). Only `--refresh-index` or `--clear-index` changes the local index.
Integrations can pass the hidden `--expected-revision N` to reject a stale preview
with `QUALITY_STALE` (exit 1). See the [project tuning guide](project-tuning.en.md) or `ecc doc tuning` for comparisons and sampling limits.

## 13. gdsview — open a step GDS in KLayout

```bash
ecc gdsview --project <project> --workspace <workspace> --step <step>
```

Opens the GDS published by the selected workspace step in KLayout's interactive
`LayoutView`. The command searches that step's `output` directory for exactly one
`*.gds` or `*.gds.gz` file, loads it, fits the hierarchy, and keeps the KLayout
window open until it is closed. It does not create a PNG.

The command launches the KLayout GUI executable and passes it the selected GDS;
it does not add a separate PyQt/PySide dependency to the ECC CLI or change the
ECOS Studio AppImage. KLayout supplies its own Qt runtime. The executable is
looked up only when `gdsview` runs.

Not every flow step publishes GDS. If the selected step has no GDS, the command
returns `gds_view_unavailable` and lists the steps in the workspace that do have
GDS outputs. If more than one GDS is present, it returns
`gds_view_ambiguous` with the candidate paths. A missing KLayout GUI executable
or Linux display returns a separate diagnostic instead of silently selecting
another step.

```bash
ecc gdsview --workspace default --step harden
```

## 13.5. defview — generate geometry from a DEF

```bash
ecc defview --def layout.def.gz --workspace baseline --json
```

Pass a `.def` or `.def.gz` file to `--def`. ECC uses the selected workspace's LEF and
parameters to write `<workspace>/defview/output/design.edb`. The JSON record
includes `eccdb` and `log` paths. Add `--launch` to open the result in Chip Viewer.

## 13.6. edit — inspect or change layout routing

Start with `ecc edit inspect --workspace NAME --step routing`. Select a completed
`post_floorplan`, `routing` or `filler` step. Use `show` for the edit history, `verify FILE`
to validate patch JSON, and `apply FILE` to apply it (`-` reads stdin).
`ecc edit pdn` targets power and ground, while `ecc edit net` targets regular nets.
Both groups can add, move and remove wires or vias, resize wires and set status.
`export --output FILE` writes JSON for an ECCDB workspace and defaults to Tcl for
legacy wire edits. Use `reset --previous` to undo the latest ECCDB route save or
`reset` to return to the original layout. Changes commit to step output by default.
Use `--no-commit-step-output` to opt out.

## 14. chipview — open a saved geometry snapshot

```bash
ecc chipview --project <project> --workspace <workspace> --step <step>
```

This opens the same native Chip Viewer used by ECOS Studio's layout thumbnail.
The command opens `<step>/output/design.edb` first. For a legacy workspace it
validates `<step>/output/geometry/geometry.manifest` and its sidecars.
Use `--materialize-only` to check for the published bundle or prepare legacy
geometry without launching the viewer. Run it from ECOS Studio's
AppImage terminal so `ECOS_CHIP_VIEWER_BIN` points at the packaged
`chip-viewer-native`. An explicit executable path can be supplied with that
variable when using a development checkout.

The command checks the project, workspace, flow step, saved layout, Viewer
binary, and Linux display environment before spawning the detached Viewer. If
any prerequisite is missing, it returns a diagnostic with the expected path and
the remediation. Viewer stdout and stderr are saved under
`<workspace>/.chip-viewer/logs/`.

The command accepts `--plain` for one stable key-value result and `--json` for a
JSON record array. A successful result includes `status=started`, the selected
step, the `eccdb` or `manifest` path, the resolved Viewer path, the Viewer PID, and the two
log paths. It returns exit code `1` for a missing or invalid workspace/geometry,
an unavailable Viewer or display, or a Viewer that exits during startup. The
most useful error codes are `chipview_step_not_found`,
`chipview_geometry_invalid`, `chipview_viewer_unavailable`,
`chipview_display_unavailable`, and `chipview_launch_failed`.

The AppImage itself is not parsed as a GDS input. The command only needs the
packaged executable to be discoverable through `ECOS_CHIP_VIEWER_BIN` (injected
by the ECOS Studio built-in terminal),
`ECOS_ELECTRON_RESOURCES_PATH/binaries/chip-viewer-native`, or `PATH`. If none
is executable, run the command from the AppImage's built-in terminal or set
`ECOS_CHIP_VIEWER_BIN` explicitly. The command never falls back to
`gdsview`.

Harden can finish successfully without publishing its optional layout. If the
snapshot is unavailable, open an earlier physical step such as `filler`.

```bash
ecc chipview --workspace default --step filler
```

## 14.5 fe — the RTL frontend

ECC-FE checks a design before it enters the RTL-to-GDS flow (review,
elaboration, lint and, for a CPU, simulation). It is a separate program,
`ecc-fe`, installed and released on its own. `ecc fe` runs it:

```bash
ecc fe init my_core --kind rtl --top core --filelist rtl/core.f
ecc fe run --project my_core
ecc fe status --project my_core
ecc fe --help
```

Everything after `fe` goes to `ecc-fe` unchanged, `--help` included, and its
output, streams and exit status come back unchanged. ECC does not know the
commands of ECC-FE; `ecc fe --help` and the ECC-FE documentation describe
them. ECC-FE names itself `ecc fe` in what it prints, so a command it
suggests can be typed back as shown.

ECC finds `ecc-fe` the way it finds its other external tools: when
`CHIPCOMPILER_ECC_FE_ROOT` names an ECC-FE installation (a release archive
or a source checkout), `bin/ecc-fe` under it is used; otherwise `ecc-fe` is
looked up on `PATH`. When neither gives an executable, `ecc fe` exits with
status 127.

The two tools meet in one place: `ecc-fe handoff` writes a manifest of a
design that passed the frontend, and `ecc rtl import --from-fe` imports it
(§8.5):

```bash
ecc fe handoff --project my_core
ecc rtl import --from-fe my_core/handoff/default --project /projects/chip
```

## 15. Typical end-to-end workflow

```bash
ecc init gcd && cd gcd
# drop in RTL, edit ecc.toml (top/clock/frequency, pdk.root, flow.preset) —
# or set the declarations without opening an editor:
ecc project set design.top gcd && ecc project add design.rtl rtl/gcd.v
ecc pdk set-root ~/pdk/icsprout55-pdk   # (optional) wire in a manually downloaded PDK
ecc doctor                         # environment check (PDK/yosys/slang/components)
ecc check                          # validate the project config before running
ecc run --preset rtl2gds           # run the full chain in one shot (synthesis→…→harden)
ecc run                            # run again: all successful → no_op; interrupted/failed → auto-resume
ecc status                         # step status; on failure:
ecc log placement                  # the failing step's log (TEXT mode highlights error lines)
ecc param set placement:place.target_density 0.55   # tune a parameter and re-run
ecc run --overwrite --preset rtl2gds
ecc param set placement:place.target_density 0.65 --workspace default   # or tweak one workspace locally, no ecc.toml change
ecc run --workspace default        # continues from the invalidated step
ecc run --workspace default --only placement --force   # or re-run a single step in place (--force needed once successful)
ecc run --workspace default --from cts --to routing  # or re-run a range in place
ecc workspace refresh default      # re-apply ecc.toml inputs/PDK/preset changes to the workspace without running
ecc config placement                   # config files actually in effect for that step
ecc signoff inspect                # signoff readiness (blocked still exits 0)
ecc signoff export -o gcd_signoff.tar.gz    # export the signoff package once ready
ecc report summary                 # text design summary (signoff/<design>_design_summary.txt)
ecc report qor                     # QoR overall score report (signoff/<design>_qor_report.txt)
ecc report checklist               # signoff checklist report (signoff/checklist_report.txt)
ecc report step drc                # preview one step's feature/analysis/checklist (read-only)
ecc gdsview --workspace default --step harden
ecc chipview --workspace default --step filler
```

Creating multiple managed workspaces for comparison experiments (each an independent directory, no interference):

```bash
# Choose the id before the first run so the generated manifest registers it.
ecc init gcd && cd gcd
ecc run --workspace baseline --preset rtl2gds                 # baseline: default parameters
ecc run --workspace exp1 --preset rtl2gds --set placement:place.target_density=0.65
ecc status --workspace exp1
ecc log --workspace exp1
ecc report qor --workspace baseline    # compare the QoR reports of the two runs
ecc report qor --workspace exp1 --compare baseline

# With a ready-made synthesis netlist, a range workspace can also start from an
# intermediate step (entry-input requirements in §5.1):
ecc run --workspace pnr --from prefloorplan --to routing
```

A design with hard macros can switch to manual placement instead (full contract in §9.5):

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0 --workspace default
ecc run --workspace default   # resume from macro_placement with manual positions
ecc macro show --workspace default
```

Once `project.json` exists, project-scoped inspection, signoff, and report commands select among declared workspaces; a single active workspace is auto-selected, while multiple active workspaces require an explicit `--workspace NAME` (otherwise `workspace_required` is reported, listing the available names). A workspace no longer in use can be dropped from auto-selection by changing its `status` to `archived` in `project.json`.

## 16. Automation and safety boundaries

This section adds operating rules for automation, agents, and batch experiments; the command contracts above still apply.

### 16.1 Public boundaries and state claims

- Change project, workspace, parameter, macro, PDK, run, report, and signoff state only through the public `ecc` CLI.
- Never bypass the CLI by editing `ecc.toml`, `project.json`, `home/params.toml`, `home/flow.json`, managed JSON/Tcl, analysis reports, or checklists directly.
- If the CLI does not expose a field, report the capability gap — do not invent commands or force-write internal files. Parse `--plain` output as repeated `key=value` records; it is not JSON, and never `eval` or `source` it.
- Report four things separately: CLI success, completion of the requested flow, QoR/signoff gate results, and export reproducibility. Missing data is not zero, and ECC export-ready is not foundry tapeout certification.

### 16.2 Experiments, recovery, and diagnosis

Run serially by default — never run, tune, refresh, or export the same workspace concurrently. Give every new candidate its own workspace, and record its inputs, PDK/library, tool versions, parameter overrides, seed, thread count, device, resource budget, and raw reports. Before recovering a run, look at `status`, `log`, and the ledger; prefer `--resume` or an exact range rerun, and never `--overwrite`, delete directories, or kill unrelated processes without confirmation. On failure, keep the first error and its context, then check in order: versions, project declaration, workspace registration, `doctor`, PDK/library files, entry inputs, and the failed step's log. Do not manufacture success by relaxing constraints, lowering frequency, dropping corners, or skipping verification.
### 16.3 Automation contract: exit codes and packaged smoke

`ecc signoff check` always prints its JSON records, including when a gate is not
clean. Automation should inspect both the summary record and the process exit code:
`0` means pass. `6` means a required gate failed, including `lec_stale` under
`physical_signoff`. `7` means no required gate failed but at least one is `unknown`
(for example, a missing or ambiguous proof). Usage errors
remain `2`; the existing workspace/process codes (`20`–`23`) are unchanged.

A packaged executable can be checked against a real project without importing the
source tree:

```bash
python packaging/cli_smoke.py \
  --binary dist/ecc \
  --project /path/to/gcd \
  --workspace default
```

The smoke runner checks `status`, `report step`, `report project`, `signoff check`,
and `pdk verify`, requires each command to emit a non-empty JSON record array, and
preserves non-zero quality-gate codes for CI reporting.
