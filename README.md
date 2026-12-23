# ECOS Chip Compiler (ECC)

<div align="center">

**Open-Source Chip Design Automation Solution**

[![ECC](https://img.shields.io/badge/ECC-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc)
[![ECC-Tools](https://img.shields.io/badge/ECCTools-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc-tools)
[![License](https://img.shields.io/badge/License-Apache_2.0-121011?style=for-the-badge&logo=apache&logoColor=white)](LICENSE)

[![Python](https://img.shields.io/badge/Python-121011?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Nix](https://img.shields.io/badge/Nix-121011?style=for-the-badge&logo=nixos&logoColor=white)](https://nixos.org/)

[![documentation](https://img.shields.io/badge/documentation-121011?style=for-the-badge)](README.md)
[![文档](https://img.shields.io/badge/文档-121011?style=for-the-badge)](README.cn.md)

</div>


## Overview

ECOS Chip Compiler is an **open-source chip design automation solution** that integrates EDA tools (Yosys, [**ECC-DreamPlace**](https://github.com/openecos-projects/ecc-dreamplace), [**ECC-Tools**](https://github.com/openecos-projects/ecc-tools), KLayout) to achieve complete RTL-to-GDS design flow. Developed and maintained by the [**ECOS Team**](https://github.com/openecos-projects).

The GUI (ECOS Studio) has been moved to the [ecos-studio](https://github.com/openecos-projects/ecos-studio) repo.

**How to use:**
- **CLI (`ecc`)** - Project-oriented command-line flow execution
- **Python API** - Use `chipcompiler` as a library


## Installation

### Install a test release with ecosup

Use [ecosup](https://github.com/openecos-projects/ecos-installer) on Linux
x86_64 (glibc 2.34+, fontconfig, libxcb). Alpha is the default test channel.
`stable` is an alias for `alpha`. Nightly publishes daily when components change.
Choose one of these installs.

```sh
ecosup install --channel alpha                       # default backend and standard 9T
ecosup install --channel nightly --pdk-profile lite
ecosup install --channel nightly --version v0.1.0-nightly.20261215 --pdk-profile full
```

Use a published tag for `--version`. Add `--ecc-only` for just the compiler.
The managed backend includes Yosys, Sizer and Kepler Formal. Its wrapper sets
the PDK root. See [development and distribution checks](docs/development.md#kepler-formal-lec-engine)
for the Kepler Apache-2.0 history and the KLayout GPL audit.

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
`ecc-dreamplace`), then run ECC via the flake:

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
uv sync --no-build-isolation-package ecc-dreamplace --no-build-isolation-package ecc-tools-bin --verbose
```

See the [Development Guide](docs/development.md) for the full setup.

To build the installable CLI bundle yourself (the same PyInstaller pipeline
as the official release):

```bash
ECOS_PYINSTALLER_MODE=onedir uv run --no-sync --managed-python \
  pyinstaller ecc.spec --clean --noconfirm
# rebuilds dist/ecc/ (onedir, ~0.9G; the first run triggers dreamplace's cmake install, which is normal)

# Install locally (overwrite your install location, e.g. ~/.local/ecc;
# a PATH symlink pointing at it needs no change)
rm -rf ~/.local/ecc && mkdir -p ~/.local/ecc && cp -a dist/ecc/. ~/.local/ecc/
ecc --help            # verify the expected commands are listed
```

## Quick Start

The commands below use the installed `ecc`. Without installing, prefix each
command with `nix run . --` (e.g. `nix run . -- init gcd`).

The default ecosup backend configures Yosys and the ICS55 PDK.
The Nix flake provides Yosys. Set `pdk.root` for an external PDK.

Create a project and add your RTL:

```bash
ecc init gcd
ecc project set design.rtl /path/to/gcd.v --project gcd  # example: docs/examples/gcd/gcd.v
```

`ecc init` generates `gcd/ecc.toml` and a five-field timing template at
`gcd/timing_constraints_template.tcl` (default clock: `clk`, 100 MHz). Edit the
template for your design; complete SDC files must first be converted to this input format.
`ecc init` leaves `pdk.root` empty. In that case, ECC uses the first nonempty
variable in the order `ECC_PDK_ROOT`, `CHIPCOMPILER_ICS55_PDK_ROOT`.
The standard ecosup wrapper sets `ECC_PDK_ROOT`. To save the path for this
project, run `ecc pdk set-root /path/to/icsprout55-pdk --project gcd`.

```toml
[design]
name = "gcd"
top = "gcd"
rtl = ["/path/to/gcd.v"]
sdc = "timing_constraints_template.tcl"

[pdk]
name = "ics55"
root = "/path/to/icsprout55-pdk"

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
| `ecc doc <topic>` | Read the bundled guides (`config` reference, `ug` user guide, `tutorial`) in the terminal |
| `ecc run` | Run the configured RTL-to-GDS flow (`--preset` overrides for one run) |
| `ecc status` | Show a quick run/step progress summary |
| `ecc log [step]` | Show available logs or step log content |
| `ecc config [step]` | Show resolved project or step configuration |
| `ecc param` | Manage parameter overrides (`list`, `show`, `set`, `unset`, `diff`) |
| `ecc pdk` | Manage and verify PDK contents (`set-root`, `show`, `verify`, `unset`) |
| `ecc project` | Edit project declarations in `ecc.toml` (`set`, `unset`, `add`, `remove`, `show`) |
| `ecc workspace` | Import existing workspaces or refresh them from project configuration |
| `ecc signoff` | Inspect readiness and export the signoff package |
| `ecc report` | Write design-summary, QoR, checklist, and step reports |
| `ecc report snapshot` | Save the committed Engineering Snapshot to a new external JSON file |
| `ecc report project` | Rank all declared workspaces by saved QoR and display flow/step/checker states |
| `ecc compare run` | Compare two saved Engineering Snapshot JSON files without running EDA |
| `ecc version` | Show ECC runtime and component versions |
| `ecc gdsview` | Open a workspace step's GDS in the KLayout viewer |
| `ecc chipview` | Open a workspace step's geometry snapshot in Chip Viewer |
| `ecc check-update` | Check the configured static test channel for updates |
| `ecc fe ...` | Run the ECC-FE RTL frontend; arguments go to `ecc-fe` unchanged |

Project commands accept `--project <dir>` (defaults to the current directory).
Most commands support `--plain` output for scripting.

Inside a project root, `--project` defaults to the current directory. Inside a managed
workspace root, commands infer the owning ancestor project and current workspace;
explicit selectors take precedence. For external workspaces, pass `--project` if its
owner cannot be discovered. Workspace-scoped parameter commands now default to that
workspace when invoked there; invoke them from the project root for project scope.

The full guides ship with the CLI and work offline: `ecc doc ug` (user guide,
`--lang cn` for 中文), `ecc doc config` (configuration reference), and
`ecc doc tutorial` (step-by-step first flow).


## Features

- **Complete RTL-to-GDS Flow** - Synthesis, placement, routing, timing optimization
- **Open-Source EDA Integration** - Yosys (synthesis), ECC-DreamPlace (placement), ECC-Tools (CTS, routing, signoff), KLayout (viewer)
- **CLI Automation** - Scriptable flow execution from command line
- **Portable Deployment** - Installer or Nix

## 🛠️ Integrated Tools

| Tool | Purpose | Status |
|------|---------|--------|
| [Yosys](https://github.com/YosysHQ/yosys) | RTL Synthesis | ✅ |
| [ECC-DreamPlace](https://github.com/openecos-projects/ecc-dreamplace) | Placement | ✅ |
| [ECC-Tools](https://github.com/openecos-projects/ecc-tools) | Physical Design (CTS, Routing, Signoff) | ✅ |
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
- [ECC-DreamPlace](https://github.com/openecos-projects/ecc-dreamplace) - Placement
- [ECC-Tools](https://github.com/openecos-projects/ecc-tools) - Physical Design Backend
- [KLayout](https://www.klayout.de/) - Layout Viewer
- [nixpkgs](https://github.com/NixOS/nixpkgs) - A collection of Nix packages

<div align="center">

**Built by the ECOS Team**

[Report Issues](https://github.com/openecos-projects/ecc/issues) · [Discussions](https://github.com/openecos-projects/ecc/discussions)

</div>
