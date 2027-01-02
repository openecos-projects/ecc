# ECOS Chip Compiler (ECC)

<div align="center">

**Open-Source Chip Design Automation Solution**

[![ECC](https://img.shields.io/badge/ECC-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc)
[![ECC-PlaceOpt](https://img.shields.io/badge/ECC--PlaceOpt-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc-placeopt)
[![ECC-Tools](https://img.shields.io/badge/ECCTools-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc-tools)
[![Release](https://img.shields.io/github/v/release/openecos-projects/ecc?include_prereleases&style=for-the-badge)](https://github.com/openecos-projects/ecc/releases/latest)
[![License](https://img.shields.io/badge/License-Apache_2.0-121011?style=for-the-badge&logo=apache&logoColor=white)](LICENSE)

[![Python](https://img.shields.io/badge/Python-121011?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Nix](https://img.shields.io/badge/Nix-121011?style=for-the-badge&logo=nixos&logoColor=white)](https://nixos.org/)

[![documentation](https://img.shields.io/badge/documentation-121011?style=for-the-badge)](README.md)
[![文档](https://img.shields.io/badge/文档-121011?style=for-the-badge)](README.cn.md)

</div>


## Overview

ECOS Chip Compiler is an **open-source chip design automation solution** that integrates EDA tools (Yosys, [**ECC-PlaceOpt**](https://github.com/openecos-projects/ecc-placeopt), [**ECC-Tools**](https://github.com/openecos-projects/ecc-tools), KLayout) to execute a complete 17-step RTL-to-GDS design flow (`v0.2.0-alpha.2.post1`). Developed and maintained by the [**ECOS Team**](https://github.com/openecos-projects).

The GUI (ECOS Studio) has been moved to the [ecos-studio](https://github.com/openecos-projects/ecos-studio) repo.

**How to use:**
- **CLI (`ecc`)** - Project-oriented command-line flow execution
- **Python API** - Use `chipcompiler` as a library


## Installation

### Quick install (Linux x86_64, `v0.2.0-alpha.2.post1`)

Install the signed Alpha release (`v0.2.0-alpha.2.post1`) from Cloudflare R2
(<https://release.openecos.com>) with one command:

```bash
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | bash
```

This bootstraps [ecosup](https://github.com/openecos-projects/ecos-installer) and
installs ECC (`v0.2.0-alpha.2.post1`), ECC-PlaceOpt, Yosys, Kepler Formal, and
the ICS55 v2 (9T) `standard` PDK profile (with automatic routing across CNB,
GitHub Releases, and Cloudflare R2). See [Releases](https://github.com/openecos-projects/ecc/releases/latest)
for release artifacts and checksums.

### Install a signed 9T snapshot

For explicit digest pinning or a private mirror, use an existing
[ecosup](https://github.com/openecos-projects/ecos-installer)
installation on Linux x86_64 (glibc 2.34+, fontconfig, libxcb). Verify the
client release and root keys through an independent trusted channel. Obtain
the signed 9T snapshot's SHA-256 and ECC commit from the release provider.
If the trusted client or a compatible snapshot is unavailable, use the
source build below. Older public bootstrap scripts may install an incompatible PDK.

Review the plan first. The standard backend includes ECC, ECC-PlaceOpt, Yosys,
Kepler Formal, and the ICS55 v2 (9T) PDK. Five Liberty groups cover the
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

The default channel is `alpha`. For a Nightly release, add `--channel nightly
--version TAG` to `resolve` and `install` using a tag from the signed channel history. See the
[distribution checks](docs/development.md#kepler-formal-lec-engine) for
Kepler and KLayout licensing.

### ICS55 9T profiles

For ICS55, ECC requires the mainline v2 (9T) PDK. All NLDM profiles
use the `ics55-v2` base, LEF, RCX and four GDS groups
(three standard-cell files and two IO files). Each corner covers HVT, LVT and SVT.

| Profile | Coverage | Add to an existing installation |
|---|---|---|
| `lite` | MAX, TYP and MIN (9 libraries) | `ecosup pdk add lite` |
| `standard` (default) | Lite plus WCL and ML (15 libraries) | `ecosup pdk add standard` |
| `full` | All 16 NLDM corners (48 libraries) | `ecosup pdk add extra` from standard, or `ecosup pdk add full` |
| `ccs` | Optional current-source models, nine packages across Vt and process | `ecosup pdk add ccs` |

```sh
ecosup pdk status
ecc pdk verify --profile standard --json
ecc pdk verify --root /path/to/icsprout55-pdk --profile auto --json
ecc doctor
ecc version --json
ecc check-update
```

Verification defaults to `standard`. Choose `lite`, `standard` or `full` to require
that level. `auto` accepts at least lite and reports the highest complete
NLDM profile. The seven upstream v2 archives provide the full profile. CCS
is checked separately. On failure, read the final JSON record for
`missing_files`, `missing_pdk_tier` and `install_hint`. See [PDK validation](docs/pdk.md#9t-installation-validation).

`ecc version --json` reports the build, protocol versions, supported PDK
profiles and the PDK schema. `ecc --version` prints one line. `ecc check-update`
checks the static Nightly index by default. Set `ECC_UPDATE_CHANNEL_URL`
to an Alpha or Nightly index URL (or comma-separated mirrors) or set
`ECC_OFFLINE=1` to skip network access.

### Nix

With [Nix](https://nixos.org/) installed, clone the repository **with
submodules** (required — `chipcompiler/thirdparty/` pulls in `ecc-tools` and
`ecc-placeopt`), then run ECC via the flake:

```bash
git clone --recursive https://github.com/openecos-projects/ecc.git
cd ecc
nix run . -- --help
```

If you already cloned without `--recursive`:

```bash
git submodule update --init --recursive
```

### Build from source

For Python development with `uv`, clone the repository as above (with
`--recursive`), then set up the workspace — the recommended way to develop
from source:

```bash
uv sync --no-build-isolation-package ecc-tools-bin --verbose
```

`ecc-placeopt` runs as a separate standalone binary: install it via `ecosup`,
build it with `nix build .#ecc-placeopt`, or set `CHIPCOMPILER_ECC_PLACEOPT_ROOT`
to a local directory containing `bin/ecc-placeopt`. See the
[Development Guide](docs/development.md) for the full setup.

To build the installable CLI bundle yourself (the same PyInstaller pipeline
as the official release):

```bash
ECOS_PYINSTALLER_MODE=onedir uv run --no-sync --managed-python \
  pyinstaller ecc.spec --clean --noconfirm
# rebuilds dist/ecc/ (onedir; pair with an external ecc-placeopt installation via ecosup or CHIPCOMPILER_ECC_PLACEOPT_ROOT)

# Check the new build before selecting it for the current shell.
dist/ecc/ecc version --json
```

Confirm the protocol fields listed above. A local bundle without CI build
metadata can report an `unknown` commit. For a local build, verify the source
commit with `git rev-parse HEAD`. Keep the
bundle together. In a fresh shell in the checkout, use
`export PATH="$PWD/dist/ecc:$PATH"` for the local build. Set up the PDK
and backend tools as in [tutorial §2.3](docs/guides/ecc-tutorial.en.md).

```bash
ecc doctor
```

## Quick Start

The commands below use the installed `ecc`. Without installing, prefix each
command with `nix run . --` (e.g. `nix run . -- init gcd --example gcd`).

The default ecosup backend configures Yosys and the ICS55 PDK.
The Nix flake provides Yosys. Set `pdk.root` for an external PDK.

Create a project with the bundled GCD example. ECC writes the RTL and
registers the source file.

```bash
ecc init gcd --example gcd
```

`ecc init` generates `gcd/ecc.toml` and a five-field timing template at
`gcd/timing_constraints_template.tcl` (default clock: `clk`, 100 MHz). Edit the
template for your design; complete SDC files must first be converted to this input format.
`ecc init` leaves `pdk.root` empty. In that case, ECC uses the first nonempty
variable in the order `ECC_PDK_ROOT`, `CHIPCOMPILER_ICS55_PDK_ROOT`.
`ecosup exec` sets `ECC_PDK_ROOT` in the managed environment. To save the path for this
project, run `ecc pdk set-root /path/to/icsprout55-pdk --project gcd`.

```toml
[design]
name = "gcd"
top = "gcd"
rtl = ["rtl/gcd.v"]
clock_port = "clk"
frequency_mhz = 100.0
sdc = "timing_constraints_template.tcl"

[pdk]
name = "ics55"
root = "" # use the managed environment or set an external PDK path

[flow]
preset = "rtl2gds" # rtl2gds | syn_sta | synthesis_lec
```

Then validate and run:

```bash
ecc param set emir.technology_file_path /path/to/process.tech --project gcd
ecc check --project gcd
ecc run --project gcd
ecc status --project gcd
ecc log --project gcd
```

By default, named workspaces are created at `<project>/<workspace-id>`. To
create or select one at an exact external directory, pass the absolute path as
the `--workspace` selector:

```bash
ecc run --project gcd --workspace /data/ecc/gcd/experiment
ecc workspace import recovered --project gcd --path /archive/ecc/gcd/recovered
ecc run --project gcd --workspace recovered --resume
```

For `ecc run`, a single-segment value is a workspace name and keeps the
project-local layout; an absolute value is an external workspace path. The
path basename is used as the new workspace ID unless the path is already
registered. `project.json` records the canonical path, so later commands can
select the workspace by its registered ID.

## CLI Commands

Run `ecc --help` (or `ecc <command> --help`) for full usage. Common commands:

Legacy `runs/` projects and older workspace formats are not migrated; create a
new project and workspace with this ECC.

| Command | Description |
| --- | --- |
| `ecc init <name>` | Create a project skeleton and `ecc.toml` |
| `ecc check` | Validate RTL, constraints, PDK, tools, and config |
| `ecc doctor` | Probe host environment: PDK, yosys (+slang), bundled tools |
| `ecc doc <topic>` | Read the bundled guides (`config` reference, `ug` user guide, `tutorial`, `tuning`) in the terminal |
| `ecc rtl import` | Copy RTL, a filelist or a frontend handoff into the project |
| `ecc capabilities` | List discovered tool adapters and flows |
| `ecc area-estimate` | Estimate mapped cell area with Yosys |
| `ecc timing-estimate` | Measure mapped area and zero-wireload timing |
| `ecc run` | Run the configured RTL-to-GDS flow (`--preset` overrides for one run) |
| `ecc status` | Show a quick run/step progress summary |
| `ecc log [step]` | Show available logs or step log content |
| `ecc config [step]` | Show resolved project or step configuration |
| `ecc param` | Manage parameter overrides (`list`, `show`, `set`, `unset`, `diff`) |
| `ecc pdk` | Manage and verify PDK contents (`set-root`, `show`, `verify`, `inspect`, `unset`) |
| `ecc project` | Edit project declarations in `ecc.toml` (`set`, `unset`, `add`, `remove`, `show`) |
| `ecc flow` | Inspect, validate or edit the flow and step selection |
| `ecc macro` | Manage manual macro placement |
| `ecc process` | Inspect, cancel or reconcile run processes |
| `ecc workspace` | Create, fork, check, repair or refresh workspaces |
| `ecc edit` | Inspect and edit layout wires and vias |
| `ecc defview` | Generate geometry from a DEF |
| `ecc signoff` | Inspect readiness and export the signoff package |
| `ecc report` | Write summaries, QoR comparisons and checklists or inspect step evidence |
| `ecc report snapshot` | Save the committed Engineering Snapshot to a new external JSON file |
| `ecc report project` | Rank all declared workspaces by saved QoR and display flow/step/checker states |
| `ecc report tuning` | [Compare measured PPA, choose the next experiment and preview resource costs](docs/guides/project-tuning.en.md) |
| `ecc compare run` | Compare two saved Engineering Snapshot JSON files without running EDA |
| `ecc sweep` | Run deterministic parameter sweeps |
| `ecc explore` | Rank, export or promote sweep candidates |
| `ecc diagnose run` | Diagnose workspace failures and review recovery options |
| `ecc receipt` | Summarize saved experiment evidence |
| `ecc repro` | Replay a quarantined attempt in isolation |
| `ecc reproducible` | Export, inspect or verify evidence packages |
| `ecc version` | Show ECC runtime and component versions |
| `ecc gdsview` | Open a workspace step's GDS in the KLayout viewer |
| `ecc chipview` | Open a workspace step's geometry snapshot in Chip Viewer |
| `ecc check-update` | Check the configured static test channel for updates |
| `ecc fe ...` | Run the ECC-FE RTL frontend; arguments go to `ecc-fe` unchanged |

The estimate commands require `--project <dir>`.
Most commands support `--plain` output for scripting.

Inside a project root, `--project` defaults to the current directory. Inside a managed
workspace root, commands infer the owning ancestor project and current workspace;
explicit selectors take precedence. For external workspaces, pass `--project` if its
owner cannot be discovered. Workspace-scoped parameter commands now default to that
workspace when invoked there. Run them from the project root for project scope.
See [user guide §1.1](docs/guides/ecc-user-guide.en.md).

Use `ecc doc ug`, `ecc doc config`, `ecc doc tutorial` and `ecc doc tuning`
to read the bundled guides offline. Add `--lang cn` for Chinese.
`ecc report quality` remains an alias for `ecc report tuning`.

### Plan a trial from a completed workspace

Run `ecc report tuning` in a registered workspace to inspect measured PPA and
per-step costs. To improve setup slack while protecting hold slack, preview one
edit with a minimum measured hold slack.

```bash
ecc report tuning --objective sta_setup_wns \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}' \
  --set timing_opt.hold_margin=0.05
```

Both values are examples. Here `--set` only previews an edit. A valid edit can
still miss the target in a measured trial. See [the worked example and rerun
instructions](docs/guides/project-tuning.en.md) or run `ecc doc tuning`.

## Features

- **Complete 17-Step RTL-to-GDS Flow** - Synthesis, floorplanning, PlaceOpt placement/CTS/routing optimization, extraction, STA, and signoff
- **Open-Source EDA Integration** - Yosys (synthesis), ECC-PlaceOpt (placement, CTS, and routing optimization), ECC-Tools (floorplan, extraction, STA, physical verification, signoff), KLayout (viewer)
- **CLI Automation** - Scriptable flow execution from command line
- **Portable Deployment** - Signed ecosup snapshots (Cloudflare R2 / GitHub Releases / CNB) or Nix

## 🛠️ Integrated Tools

| Tool | Purpose | Status |
|------|---------|--------|
| [Yosys](https://github.com/YosysHQ/yosys) | RTL Synthesis | ✅ |
| [ECC-PlaceOpt](https://github.com/openecos-projects/ecc-placeopt) | Placement, CTS, and Routing Optimization | ✅ |
| [ECC-Tools](https://github.com/openecos-projects/ecc-tools) | Physical Design Backend (Floorplan, Extraction, STA, Signoff) | ✅ |
| [KLayout](https://www.klayout.de/) | Layout Viewer | ✅ |

## Documentation

- [Documentation Index](docs/index.md) - Complete navigation
- [Development Guide](docs/development.md) - Setup and workflows
- [Examples](docs/examples/) - Usage examples

## Contributing

Contributions welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for the rules
and review expectations, and the [Development Guide](docs/development.md) for
setup instructions.

## Acknowledgments

Special thanks to these open-source projects:

- [Yosys](https://github.com/YosysHQ/yosys) - RTL Synthesis
- [ECC-PlaceOpt](https://github.com/openecos-projects/ecc-placeopt) - Placement, CTS, and Routing Optimization
- [ECC-Tools](https://github.com/openecos-projects/ecc-tools) - Physical Design Backend
- [KLayout](https://www.klayout.de/) - Layout Viewer
- [nixpkgs](https://github.com/NixOS/nixpkgs) - A collection of Nix packages

<div align="center">

**Built by the ECOS Team**

[Report Issues](https://github.com/openecos-projects/ecc/issues) · [Discussions](https://github.com/openecos-projects/ecc/discussions)

</div>
