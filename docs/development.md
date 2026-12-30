# Development Guide

In workspace paths, `NN` denotes the step index. Read the actual directory name from the matching `steps[].directory` in `home/flow.json`.

Development environment setup and workflows for ECOS Chip Compiler, including
how to extend the `ecc` CLI. All code paths are relative to the `ecc`
repository root.

## Installation

ECC is managed with `uv`. The main ECC workspace installs `ecc` from the local
source tree in editable mode.

If Nix is available, enter the development shell before running `uv sync`:

```bash
nix develop
```

If Nix is not available, run the same `uv sync` commands in your normal shell
after installing the required system packages for native builds.

### ECC Workspace

From the `ecc` repository root:

```bash
uv sync --no-build-isolation-package ecc-dreamplace --no-build-isolation-package ecc-tools-bin --verbose
source .venv/bin/activate
```

This creates the Python virtual environment and installs:

- `ecc` from the local source tree.
- `ecc-dreamplace` from `chipcompiler/thirdparty/ecc-dreamplace`.
- `ecc-tools-bin` from `chipcompiler/thirdparty/ecc-tools`.

`ecc` is editable, so Python source edits are picked up on the next import.
DreamPlace also installs Python modules and native runtime files through CMake.
After changing those files or cleaning the native build, refresh the workspace
copy before starting Studio:

```bash
uv sync --reinstall-package ecc-dreamplace --no-build-isolation-package ecc-dreamplace --no-build-isolation-package ecc-tools-bin
```

### Auto-load With direnv

```bash
direnv allow
```

`direnv` enters the Nix development shell automatically when you `cd` into the
repository.

## Package Builds

Build Python packages with uv:

```bash
uv build
```

Wheel and source distributions are written to `dist/`.

To build the installable PyInstaller CLI bundle yourself, see
[README - Build from source](../README.md#build-from-source).

### Native dependencies in hosted CI

The default CI mode downloads native wheels from successful `ci.yml` runs for
the exact ecc-tools and DreamPlace gitlink commits. If a matching run is still
queued or running, `.github/scripts/download-native-wheel.py` waits up to 45
minutes. Failed/missing runs and expired/missing artifacts fail explicitly;
the resolver never substitutes another revision. Build each native repository's
pinned commit before triggering ECC when there is no run to wait for.

Manual `build-all=true` builds native dependencies from source. The manylinux
distribution's `boost-devel` does not satisfy ecc-tools' exact Boost 1.91.0
requirement. `.github/scripts/install-ci-boost.sh` installs the SHA-256-verified
1.91.0 headers and CMake package into a dedicated prefix, following ecc-tools'
wheel build, and the action passes that prefix through `CMAKE_ARGS` to both
native builds. Do not relax the native version check to accommodate a CI image.
The ECC workspace and its source-build CI use DreamPlace's `redirect` editable
mode. The `inplace` build compiles Xplace but skips CMake's installation of the native
libraries and Flute tables into the runtime package. Without that installation,
ordinary DreamPlace imports pass but placement fails with missing `cpp_to_py`.
The packaging smoke check and test load the CPU routing backend and resolve
its lookup tables before exercising a design. This does not change placement
parameters or disable routing optimization.

The 2026-11-17 failure occurred before pytest, lint, or PyInstaller ran: the
source-build jobs lacked pinned Boost, and the wheel-based lint job queried
ecc-tools while its CI was still building. Reproduce dependency setup in the
same manylinux image and mode before diagnosing a test or packaging regression.
The resolver's regression tests are in `test/packaging/test_native_wheel_ci.py`.

## Debugging

For normal debugging:

1. Sync the ECC workspace with the ECC command above.
2. Activate `.venv`.
3. Run the CLI, tests, or debugger using `.venv/bin/python`.

No extra `PYTHONPATH` override is required for normal ECC development. When a
process imports `ecc` again, Python code is read from the source tree.

Optional IDE indexing configuration:

```json
{
  "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python"
}
```

This improves navigation only. Runtime behavior follows the active uv
environment.

## Code Quality

```bash
# Format and lint
uv run ruff format chipcompiler/ test/
uv run ruff check chipcompiler/ test/

# Type check (basedpyright is the gate; ty is a cross-check)
uv run basedpyright
uv run ty check
.github/scripts/type-check-compare.sh
uv run mypy chipcompiler/

# Legacy formatters
uv run black chipcompiler/ test/
uv run isort chipcompiler/ test/
```

## Git Hooks

Install the pre-commit hooks once per clone to run ruff lint/format checks
(and the commit-message check) automatically before each commit:

```bash
uv run prek install
```

This registers both the `pre-commit` stage (ruff lint + ruff format) and the
`commit-msg` stage (conventional commit message check) from
`.pre-commit-config.yaml` (via its `default_install_hook_types`). If hooks
were already installed — or an older install lacks the commit-msg hook —
reinstall explicitly with:

```bash
uv run prek install --config .pre-commit-config.yaml --hook-type pre-commit --hook-type commit-msg --overwrite
```

## Testing

The default timing optimization flow after placement is
`placement → diff_sizing → cts → legalization → timing_optimization → routing`.
Set `[flow] skip_steps = []` to insert the optional `diff_opt` step
between `placement` and `diff_sizing`. It runs the placement-parasitic discrete sizing/buffering controller,
The controller's ordered mode/flow tuple configuration is documented in
[the configuration reference](guides/ecc-config-ref.en.md).
`diff_sizing` remains the DreamPlace standalone GR S50 lane; `timing_optimization`
is the separate ECC-Sizer step after CTS and legalization.

```bash
uv run pytest test/
uv run pytest test/tools/yosys/test_utility.py -v
uv run pytest test/ --cov=chipcompiler --cov-report=term-missing
uv run pytest test/formal/ -v
uv run pytest test/regression/test_database.py
```

See [ECCDB replacement checks](database-parity.md) for paired ICS55 flow comparisons.

Yosys synthesis inserts one tie cell per constant load bit, including top-level
output ports. Existing PDK-configured tie cells in mapped-netlist inputs are first
converted back to constants; undefined bits are resolved to zero before mapping.
This is a synthesis-output policy, not a backend placement or fanout-repair step.
The executable regression in `test/tools/yosys/test_tie_cells.py` checks literal
constants, imported ties, and repeated synthesis for the built-in PDK tie models.

### Formal Verification

z3-based formal verification. See [test/formal/README.md](../test/formal/README.md)
for details on the approach, test inventory, and known bugs found.

### Placement Regression

For frozen placement experiments with parallel execution and external OpenROAD
placement RC/GR50 timing evaluation, see
[the placement regression runner](../scripts/regression/placement/README.md).

## Add a New EDA Tool

### 1. Create Structure

```bash
mkdir -p chipcompiler/tools/<tool_name>/{configs,scripts}
touch chipcompiler/tools/<tool_name>/{__init__.py,builder.py,runner.py,utility.py}
```

### 2. Implement Interface

`builder.py`:

```python
from pathlib import Path

from chipcompiler.data import Workspace, WorkspaceStep


def build_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
) -> WorkspaceStep:
    directory = Path(workspace.directory) / f"{step_name}_<tool_name>"
    return WorkspaceStep(name=step_name, tool="<tool_name>", directory=directory)


def build_step_space(workspace_step: WorkspaceStep) -> None:
    Path(workspace_step.directory).mkdir(parents=True, exist_ok=True)


def build_step_config(
    workspace: Workspace, workspace_step: WorkspaceStep
) -> None: ...  # write the step's config files from the workspace parameters
```

`runner.py`:

```python
import subprocess

from chipcompiler.data import Workspace, WorkspaceStep


def is_eda_exist() -> bool:
    try:
        subprocess.run(["<tool_name>", "--version"], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def run_step(workspace: Workspace, step: WorkspaceStep, ecc_module=None) -> bool:
    result = subprocess.run(
        ["<tool_name>", str(step.script.main)],
        cwd=step.directory,
        capture_output=True,
    )
    return result.returncode == 0
```

`__init__.py`:

```python
from .builder import build_step, build_step_space, build_step_config
from .runner import is_eda_exist, run_step

__all__ = ["build_step", "build_step_space", "build_step_config", "is_eda_exist", "run_step"]
```

### 3. Add Configs And Scripts

- JSON templates in `configs/`.
- TCL, Python, or shell scripts in `scripts/`.

### 4. Integrate Into Flow

Update `EngineFlow.build_default_steps()` or use `add_step()`.

### 5. Write Tests

```python
import pytest
from chipcompiler.tools.<tool_name> import is_eda_exist, run_step

@pytest.mark.skipif(not is_eda_exist(), reason="<tool_name> not installed")
def test_run_step():
    pass
```

## Integrating a Thirdparty Tool

ECC uses uv for Python dependency resolution. Treat thirdparty repositories as
separate projects and keep their package-specific setup instructions in those
repositories.

### 1. Python Dependencies

Add the package to root `pyproject.toml`, then run:

```bash
uv lock
```

Then sync the ECC workspace with the command in [Installation](#installation).

### 2. Runtime Integration

Create `chipcompiler/tools/<tool>/` with `__init__.py`, `builder.py`, and
`runner.py`. Each tool must implement `is_eda_exist`, `build_step`, and
`run_step`. Integrate into the flow through `EngineFlow.build_default_steps()`
or `add_step()`.

### Sizer Development Policy

Sizer is currently treated as an external native tool, not as an ECC Python
workspace package. Do not add `ecc-sizer` to `[tool.uv.workspace]`; `uv`
resolves Python packages and lockfiles, while Sizer is a separate CMake/Nix C++
project with its own OpenROAD submodule tree.

Do not vendor Sizer under `chipcompiler/thirdparty` unless ECC intentionally
takes ownership of building and distributing that native runtime. For local
development, keep Sizer in a sibling checkout and expose its executable through
PATH. Promote it to an ECC thirdparty input only when CI, release bundles, or
end-user installs must be reproducible without a separately prepared Sizer
checkout. If that happens, prefer a Nix input or release artifact first; use a
`chipcompiler/thirdparty/ecc-sizer` checkout only if the repository is meant to
be built as part of ECC itself.

## Extending The CLI

This section is for developers who add or modify commands in the `ecc` CLI.

### CLI Architecture

```
pyproject.toml                    # scripts.ecc = "chipcompiler.cli.main:main"
chipcompiler/cli/main.py          # run(argv) / main(), a thin wrapper
chipcompiler/cli/app.py           # root typer app; invoke_typer_app() owns execution and exit codes; version / gdsview / chipview are registered here
chipcompiler/cli/commands/        # typer command definition layer (thin)
  ├── project.py                  # registration and option declarations for init/check/run/status/log/config
  ├── doctor.py                   # doctor top-level command (environment check)
  ├── param.py                    # param sub-app (list/show/set/unset/diff)
  ├── macro.py                    # macro sub-app (set/remove/show/import)
  ├── doc.py                      # doc command (render the bundled guides in the terminal)
  ├── pdk.py                      # pdk sub-app (set-root/show/verify/unset)
  ├── project_config.py           # project sub-app (set/unset/add/remove/show)
  ├── workspace.py                # workspace sub-app (import/refresh)
  ├── signoff.py                  # signoff sub-app (inspect/export)
  ├── report.py                   # report sub-app (summary/qor/checklist/step)
  ├── process.py                  # process sub-app (inspect/cancel/reconcile)
  ├── chipview.py                 # open a saved geometry snapshot in Chip Viewer
  └── gds_view.py                 # open a step GDS in KLayout
chipcompiler/cli/command_handlers/  # business logic layer (stateful / heavy)
  ├── project.py                  # init / check / run / workspace refresh (preset resolution and environment preflight)
  ├── inspect.py                  # status / log / config
  ├── doctor.py                   # doctor (assembles env_probe results into records)
  ├── param.py                    # the five param subcommands (validation + TOML edits via cli/project/toml_edit.py)
  ├── pdk.py                      # the pdk subcommands (surgical TOML edit + root source resolution)
  ├── project_config.py           # the five project subcommands (declaration schema + TOML edits via cli/project/config_fields.py)
  ├── workspace_params.py         # workspace-scoped param set/unset/list/diff (home/params.toml mutation + step invalidation)
  ├── macro.py                    # macro set/remove/show/import (macro_location.tcl render + params.toml writes)
  ├── signoff.py                  # signoff inspect/export
  ├── report.py                   # the four report subcommands (file writing + record summary)
  ├── chipview.py                 # ECCDB and geometry manifest validation, Viewer launch
  └── gds_view.py                 # GDS discovery and KLayout Viewer launch
chipcompiler/cli/core/            # framework layer
  ├── apps.py                     # shared typer app factory (create_app(): no_args_is_help, completion)
  ├── docs.py                     # locate and load the bundled guide documents for ecc doc
  ├── inputs.py                   # frozen dataclass input models per command
  ├── invocation.py               # execute_command(): context build → handler → rendering → exit code
  ├── options.py                  # shared Annotated option aliases
  ├── output.py                   # disclosure_cmd() / step-name and state normalization
  ├── records.py                  # error_record()
  ├── types.py                    # CommandContext / CommandResult / OutputMode
  └── version_info.py             # package-metadata versions for the version command (environment tool versions live in inspection/tool_versions.py)
chipcompiler/cli/inspection/      # read-only probing logic
  ├── discovery.py / config_view.py / log_view.py
  ├── step_view.py                # per-step view records for ecc report step
  ├── env_probe.py                # environment probes for doctor/run preflight (the ProbeResult model)
  └── tool_versions.py            # environment tool versions for ecc version (yosys/sizer/klayout)
chipcompiler/cli/project/         # project and manifest resolution, PDK/timing inputs, workspace selection and run dispatch
chipcompiler/params/              # parameter catalog interface, targets, journal and evidence
chipcompiler/data/config_params/  # step and PDK parameter schemas
chipcompiler/cli/rendering/       # output rendering (render / renderers / pretty / progress)
chipcompiler/engine/signoff/      # signoff collector + design/checklist reports (package, see below)
chipcompiler/analysis/qor/ # canonical QoR V5 analysis, scoring, and report contract
chipcompiler/analysis/qor/report.py # CLI QoR facade delegating to analysis.qor
```

Module placement is enforced by `test/cli/test_cli_module_layout.py`: the core
framework must live under `cli/core/`, command registration under
`cli/commands/`, all handlers under the single `cli/command_handlers/` package,
read-only probing under `cli/inspection/`, and rendering under
`cli/rendering/`; the old flat `chipcompiler/cli/*.py` modules must not be
importable. Put new files in the matching subpackage — do not create modules at
the `cli/` root.

Maintain the bilingual `config`, `ug`, `tutorial` and `tuning` sources in [guides/](guides/).
Use `chipcompiler.cli.core.docs.guide_filename` to resolve language-specific filenames.
`ecc init --example gcd` uses [the shared RTL example](examples/gcd/gcd.v).
The wheel installs `docs/` under the data prefix. Keep `ecc.spec` and the Nix
fileset in sync when adding CLI resources. Check both languages with
`pytest test/cli/test_doc.py test/packaging/test_wheel_contents.py`.

Public command ownership is strict: `ecc signoff` owns package readiness and
archive export (`inspect`, `check`, `export`); `ecc report` owns all report output
(`summary`, `qor`, `tuning`, `checklist`, `step`, `snapshot`, `project`); `ecc macro` owns manual macro
placement (`set`, `remove`, `show`, `import`); `ecc doc` renders the bundled
guides in the terminal. `ecc config [STEP]` always returns
resolved data, so it has no `--resolved` switch. Do not introduce an alias in
the wrong group or an option that does not change behavior.

### The Path Of One Command Invocation

Using `ecc check --project gcd --plain` as the example:

1. `main.py::run()` hands `sys.argv[1:]` to `app.py::invoke_typer_app(raw)` (`cli/app.py`).
2. typer parses the arguments and dispatches to `commands/project.py::check_cmd` (`cli/commands/project.py`). The command function does exactly one thing: it packs the typer parameters into the frozen dataclass `CheckInput` (defined in `cli/core/inputs.py`) and calls:
   ```python
   execute_command("check", command_input, project_handlers.check)
   ```
3. `core/invocation.py::execute_command()` (`cli/core/invocation.py`) then:
   - `build_context()`: resolves the project directory (`--project`, defaulting to cwd) → reads its sole `ecc.toml` (an unreadable file is recorded in `config_error`) → classifies the project state via `cli/project/manifest.py::classify_project()` (manifest / legacy / virgin). Manifest projects resolve a single-segment `--workspace NAME` through the `project.json` workspaces table, while an absolute `--workspace PATH` is canonicalized as an external target and matched by path before basename-based ID resolution. One active workspace auto-selects, multiple ones require the selector, and a new run target is registered before files are created. A legacy project is rejected with `legacy_workspace_unsupported`; a corrupt manifest yields `manifest_invalid`. The context derives `OutputMode` from `--plain`, records whether the selector was an explicit path, and carries `project_state` / `manifest_error` (`cli/core/types.py`).
   - Calls the handler: `handler(command_input, ctx) -> CommandResult`.
   - Legacy `runs/` projects are rejected with `legacy_workspace_unsupported` instead of being migrated.

   - Renders: `rendering/renderers.py::render_command_result()` first looks up a custom renderer in `RENDERERS[(render_key, output_mode)]`, falling back to the generic `rendering/render.py::render_result()`.
   - `raise typer.Exit(code=result.exit_code)` passes the exit code through to `invoke_typer_app`.
4. `invoke_typer_app` runs the click command and catches the `SystemExit`
   raised for both success and error exits, converting it into a process
   exit code, so tests can read the return value of `cli_main.run([...])`.

### CLI Output Conventions

Commands dispatched through `execute_command()` use a "list of records":

- The handler returns `CommandResult.ok(records)` / `CommandResult.err(records, exit_code=1)` (`cli/core/types.py`); `records` is a `tuple[dict, ...]` where each dict is one structured record.
- Two output modes (see `cli/core/invocation.py`):
  - `--plain`: `key=value` per line (values containing whitespace are quoted), for scripting/grep;
  - TEXT by default: pretty rendering; without a custom renderer it prints `key=value` with the `_cmd` suffix stripped from key names.
- Error records use `core/records.py::error_record(...)`, producing `{"kind": "error", "error": "<machine-readable-code>", ...}`; in TEXT mode `render_error` prints them as an `[error]` block. Error codes are a stable contract (e.g. `missing_config`, `run_exists`, `unknown_parameter`, `invalid_value`) and tests assert against them.
- "Next step" hints for users are uniformly generated by `core/output.py::disclosure_cmd("ecc status", project, run_id)` as a copy-pasteable full command, stored in record fields such as `inspect` / `log_cmd` / `run`.

`ecc version` formats version metadata directly; `--json` emits the versioned
desktop CLI contract. `ecc gdsview` and `ecc chipview` use the normal result
renderer and support `--plain`/`--json`.

### Compatibility and update checks

`ecc version --json` returns exactly seven fields under ADR-D7. They are
`schema_version` (2), `version`, `commit`, `cli_protocol_version` (2),
`workspace_schema_version` (3), `pdk_schema` (`ics55-v2`) and
`supported_pdk_profiles` (`ics55-9t-lite`, `ics55-9t-standard`, `ics55-9t-full`).
PDK verification reports CCS as an optional extension. The commit comes from
the CI stamp, then the ECC checkout's Git HEAD, with `unknown` as the fallback.
Run `ecc version` for the tool inventory.

`ecc check-update` reads `/v1/channels/nightly.json` on GitHub Pages with OSS
fallback. To select Alpha, point `ECC_UPDATE_CHANNEL_URL` at
`https://openecos-projects.github.io/ecos-installer/v1/channels/alpha.json`.
A comma-separated list tries mirrors in order. This override takes precedence
over `ECC_UPDATE_RELEASES_URL`, which also accepts a static
`/v1/compat/nightly-releases.json` array. `ECC_OFFLINE=1` skips all requests.
Failures and offline checks report `unknown`. The advisory reads `payload.latest`
or a bare channel payload. It makes no trust or installation decision.
Use ecosup for signature verification, rollback protection and activation.

### Adding A New Command

Using a command like `ecc check` as the example, there are 5 steps (the first 3
are mandatory, the last 2 as needed):

1. **Define the input model.** Add a frozen dataclass in `cli/core/inputs.py`.
   It must satisfy the `CommandInput` protocol (`cli/core/invocation.py`) — i.e.
   carry the two fields `output: OutputOptions` and `project: ProjectOptions`:

   ```python
   @dataclass(frozen=True)
   class CheckInput:
       output: OutputOptions
       project: ProjectOptions
       # command-private fields go here
   ```

2. **Write the handler** in `cli/command_handlers/`, with a fixed signature:

   ```python
   def check(command_input: CheckInput, ctx: CommandContext) -> CommandResult:
       if ctx.config is None:
           return CommandResult.err([error_record("missing_config", path=...)])
       ...
       return CommandResult.ok([{...}, ...])
   ```

   Conventions: handlers do not print directly and do not parse command-line
   strings; heavy logic is imported lazily (existing code routinely does
   `from chipcompiler... import ...` inside function bodies — keep that style
   to shorten CLI startup); read-only probing logic goes in `cli/inspection/`,
   while the handler assembles records.

3. **Register the typer command.** Declare the command function in
   `cli/commands/project.py` (or a new module) and register it; shared options
   use the aliases from `cli/core/options.py` directly:

   ```python
   from chipcompiler.cli.core.options import PlainOption, ProjectOption


   def register_project_commands(app: typer.Typer) -> None:
       app.command("check", help="Validate the current project setup")(check_cmd)


   def check_cmd(
       *,
       project: ProjectOption = None,
       plain: PlainOption = False,
   ) -> None:
       command_input = CheckInput(
           output=output_options(plain=plain),
           project=project_options(project),
       )
       execute_command("check", command_input, project_handlers.check)
   ```

   For a top-level single command use `app.command(...)` directly (working
   example: `cli/commands/doctor.py`, the shortest full chain); for a command
   group create `xxx_app = typer.Typer(...)` and add it in `app.py` with
   `app.add_typer(xxx_app, name="xxx")` (working example:
   `cli/commands/signoff.py`, whose subcommands reuse one handler module via
   `execute_command(..., render_key=f"signoff:{sub}")`). Note that the root app
   built in `app.py` sets `add_completion=True, no_args_is_help=True` (through
   the shared factory `cli/core/apps.py::create_app`).

4. **(Optional) Customize TEXT rendering.** The default TEXT output is
   `key=value`. For friendlier output, add a `(render_key, OutputMode)` entry
   to the `RENDERERS` dict in `cli/rendering/renderers.py`:

   - Single commands: write a pretty renderer in `cli/rendering/pretty.py`
     and register it wrapped in `_pretty(...)` under the command name (the
     existing `init/check/run/status/config` commands take this path);
   - Subcommand groups: pass `render_key` via
     `execute_command(..., render_key="param:show")` and register the
     renderer under that key (the param group takes this path).

   PLAIN needs no customization at all.

5. **Add tests.** Test placement follows ownership boundaries (see
   [AGENTS.md](../AGENTS.md), “Test Structure and Fixtures”); CLI specifics:

   - Command behavior → `test/cli/commands/test_<command>.py`; param →
     `test/cli/params/`; read-only probing → `test/cli/inspect/`; rendering →
     `test/cli/rendering/`.
   - Tests call the Python entry point directly, not a subprocess:
     ```python
     from chipcompiler.cli import main as cli_main

     rc = cli_main.run(["check", "--project", project_dir, "--plain"])
     assert rc == 0
     records = plain_records(capsys.readouterr().out)  # fixture from test/cli/conftest.py
     ```
   - Reuse the fixtures in `test/cli/conftest.py`: `create_cli_project`
     (creates a temporary project with `ecc.toml`), `create_flow_json`
     (fabricates `home/flow.json` beneath the given workspace directory),
     `create_step_dir`,
     `create_workspace_config`, `mock_pdk_validation`, and others. **Note the
     autouse `_stub_run_preflight`**: it stubs `env_probe.probe_environment` to
     return nothing, so CLI tests never depend on host tools (doctor/preflight
     tests override that stub themselves, which takes precedence).
   - Tests for engine-layer reports/signoff go in the top-level `test/` (e.g.
     `test/test_signoff_report.py`, `test/test_qor_report.py`,
     `test/test_signoff_package.py`), reusing their fixtures to fabricate
     workspaces.
   - Don't forget to register new commands in both
     `test/cli/test_typer_cli.py::test_root_help_returns_zero_and_lists_commands`
     and `test/cli/test_cli_module_layout.py` (the commands tuple).

### Extension Scenarios

#### Adding a tunable parameter (the param system)

Import parameter functionality from `chipcompiler.params`; its submodules are
an internal split. Semantic parameters live in
`chipcompiler/data/parameter_schema.py::_SEMANTIC_PARAM_REGISTRY`, and direct
tool configuration belongs in one reviewed module per owner under
`data/config_params/` (`cts.py`, `floorplan.py`, `dreamplace.py`, and so on).
A `ParamSchema` is stored in the workspace payload (`maps_to`), written to
tool configs through one or more `config_target`s (a target can fan out, apply a
value transform or carry one element of a list), or is a whitelisted PDK
`pdk_target`. `pdk_variants` give per-PDK defaults and choices, and `fork=True`
forks the PDK-effective default out to every target at each refresh. The single
derivation step is `chipcompiler/params/targets.py::derive_parameter_configs`.

Use `config_param()` for a reviewed static template field (`description` is a
required keyword argument, written per parameter by a human reviewer and
enforced by `test/data/test_descriptions.py`):

```python
# chipcompiler/data/config_params/cts.py
config_param(
    "cts.skew_bound",
    "cts",
    ("skew_bound",),
    "0.08",
    applies="cts",
    description="Allowed clock skew upper bound in ns.",
)
```

This enables `ecc param list/show/set/unset/diff`, repeated `ecc run --set
key=value`, and recursive `[params.*]` TOML parsing/writing. `ecc param list`
stays concise; use `--step <owner>` or `--all` to enumerate direct schemas.
List and object values use JSON literals on the command line.

At project-run creation, non-default `config_target` values are saved as
structured `config_overrides` in `home/params.toml`;
`data.workspace.config_overrides` replays them after every workspace
configuration refresh. PDK path schemas live in `config_params/pdk.py` and
write `[pdk.overrides]`; keep `pdk.root` on `ecc pdk set-root`. Never add
workspace input, output, temporary, generated-artifact, or STA multi-corner
liberty paths as CLI parameters. The reviewed `emir.ploc_file_path` exception
accepts an external floorplan's supply-location input for a continuation
workspace; it does not redirect generated PLOC output. Empty retains the
canonical upstream post-floorplan lookup.

`test/data/test_config_coverage.py` compares each JSON template field with
exactly one direct schema, legacy mapping, or protected-path entry. Update
that manifest whenever a template changes.
Parameter parsing lives in `chipcompiler/data/parameter_schema.py`; surgical TOML editing lives in
`cli/project/toml_edit.py`; command tests remain
in `test/cli/params/`.

#### Extending `ecc run`

`run` has two mutually exclusive paths (`run()` / `_run_workspace()` in
`cli/command_handlers/project.py`):

- **Fresh workspace**: resolve `[design]` input declarations, PDK, parameters,
  and the requested entry step; validate only that entry step's required files;
  atomically pre-register the managed name in `project.json` as `not_started`;
  preflight tools; call `create_workspace` at `<project>/<workspace-name>` for
  a name selector or the exact absolute workspace path for a path selector.
  `create_workspace` copies inputs to `origin/` and produces all step configs;
  outside the derivation paths the CLI does not rewrite those configs
  afterwards: a rerun regenerates each re-executed step's `config/*.json`
  from `home/params.toml`, and `ecc param set --workspace` / `ecc workspace
  refresh` refresh the derived configs. A normal fresh flow uses a
  preset. `--from A --to B` instead calls `rtl2gds.build_flow_range(A, B)` to
  construct the inclusive canonical range. New ranges cannot combine with
  `--preset`, `--overwrite`, `--resume`, `--only`, or `--force`.
- **Existing workspace**: first reconcile the persisted flow against the target
  via `chipcompiler/engine/reconcile.py` (proper prefix → append/extend;
  superset with all steps successful → `no_op`; divergent → `flow_mismatch`),
  then after `load_workspace`, re-run in place via `run_resume`, `run_from`, or
  `run_only` from `chipcompiler.engine.rerun`. `--from A --to B` is an
  inclusive persisted range and invalidates its downstream suffix while
  retaining downstream output files. Existing workspaces neither preflight
  fresh inputs nor rewrite copied inputs; their step configs are regenerated
  only on the derivation paths above (rerun, `ecc param set --workspace`,
  `ecc workspace refresh`).

`ecc workspace import NAME --path /absolute/workspace` uses
`cli/project/workspace_registration.py` to validate persisted workspace
identity, flow range, status, and parameter differences before atomically
adding the canonical path to `project.json`. An absolute
`ecc run --workspace /absolute/workspace` selector uses the same service when
it discovers an unregistered existing workspace.
All later commands resolve the external directory through the manifest and do
not accept a second path override.

Project preset sequences are defined in `chipcompiler/rtl2gds/builder.py`
(`build_*_flow()` / `get_flow_builders()`), not in the CLI layer.
`build_flow_range()` slices the canonical `build_rtl2gds_flow()` result, so
step names and ordering have one source of truth. Keep a sequence change
coordinated with the engine's default flow, `StepEnum`, and manifest range
mappings; the CLI only handles argument parsing, input contracts,
progress-renderer selection, and result mapping. Interactive TTY
`ecc run` uses `run_flow_with_progress()`; `--plain` and GUI use
`execute()`. Both attach the same Engineering Snapshot commit observer
so each completed step updates `home/engineering-snapshot.json`.

#### Extending environment probing (doctor / preflight)

`cli/inspection/env_probe.py` is the single probing layer:
`ProbeResult(component, status, required, detail, remediation)` plus one probe
function per component (yosys / yosys-slang / ecc-tools / dreamplace / klayout
/ sizer / pdk). Adding a component = adding a probe function and registering it
in `_PROBES`/`ALL_COMPONENTS`; `probe_environment()` guards against exceptions
(a crashing probe counts as a fail rather than aborting the sweep).
`probe_components_for_preset()` decides the current run-preflight scope: it
builds the preset's step chain (skip-filtered first) and maps each step's
tool through `_TOOL_COMPONENTS` (`ecc` → ecc-tools, `yosys` → yosys,
`kepler_formal` → kepler-formal, `dreamplace` → dreamplace, `sizer` → sizer), so every needed
component is probed exactly once. The PDK is covered
by configuration validation, slang is left to synthesis, and Sizer is also
required by doctor.

#### Extending signoff (`ecc signoff inspect/export`)

- **CLI layer**: `cli/commands/signoff.py` + `cli/command_handlers/signoff.py`.
  `inspection/discovery.py::resolve_loaded_workspace()` resolves a managed
  `--workspace NAME` in the selected project (or its sole active workspace).
  inspect reuses `engine/signoff/export.py::inspect_signoff_package` (blocked
  still exits 0); export reuses `export_signoff_package_archive`
  (`SignoffExportError` → `signoff_incomplete`).
- **Engine layer**: the `chipcompiler/engine/signoff/` package owns the signoff
  collector `SignoffPackageCollector` and the package-export APIs used by
  readiness inspection and archive generation.

#### Extending reports (`ecc report summary/qor/checklist/step`)

- **Design summary**: `ecc report summary` calls
  `chipcompiler.engine.signoff.generate_text_report`. Its implementation is
  split by responsibility (`report.py` orchestration / `report_data.py` data
  contract / `report_extract.py` parsers + workspace collection /
  `report_sections.py` section extraction / `report_timing.py` the timing chain
  / `report_text.py` formatting), all exposed through the package `__init__`.
  Add a report section through an `_extract_<family>(q)` in
  `report_sections.py` (or the timing chain) and register it from `report.py`.
- `analysis/qor/`: the canonical QoR V5 Engine. It owns metric loading,
  feature and dimension evaluation, feasibility gates, evidence, scoring,
  diagnoses, interventions, the bounded report schema, and text rendering.
  New QoR conclusions belong here; do not copy thresholds or formulas into
  the GUI or CLI.
- `analysis/qor/report.py`: the CLI `ecc report qor` facade. It delegates to
  `analysis.qor` and does not own a second scoring implementation.
- `engine/snapshot/metrics.py`: the Snapshot `qorAssessment` collector — validated metric
  records and Success-step summaries only, no scoring. Scores reach the
  Snapshot exclusively through `qorSnapshotExtension` from `analysis/qor/`
  (the legacy `qor_scoring.py` scorer was removed).
- `engine/signoff/report_checklist.py`: read-only rendering of
  `home/checklist.json` (reports unavailable on an invalid file; never writes
  back).
- CLI: `cli/commands/report.py` + `cli/command_handlers/report.py`; workspace
  resolution reuses `inspection/discovery.py` (`resolve_workspace_path` =
  side-effect-free core, `resolve_command_workspace` = core + `load_workspace`;
  shared by signoff, report, and the read-only status/log/config commands).

#### Extending project declarations (`ecc project *` / `ecc workspace refresh`)

- The editable keys of `ecc project set/unset/add/remove/show` are declared in
  `cli/project/config_fields.py::PROJECT_FIELDS` (`key` / TOML table / name /
  type / `list_value`). Add a field there and the subcommands pick it up;
  `add`/`remove` are hard-restricted to `design.rtl`
  (`unsupported_project_collection` otherwise).
- For manifest projects, `set`/`unset`/`add`/`remove` route through
  `project_application.apply_project` so `ecc.toml` and
  `project.json.base_design` update in one locked write. Legacy/virgin
  projects still edit only `ecc.toml`.
- `ecc workspace refresh` projects the current Project structure into an
  Engine workspace-update transaction. The transaction validates the expected
  revision, builds a staging Workspace, preserves Workspace-local parameter
  overrides, then exchanges the directories and advances the revision once.
  It still runs the fresh-workspace environment preflight (`preset: rtl2gds`
  requires the full tool set even though no step executes). A non-manifest
  project reports `workspace_refresh_requires_managed_workspace`. Before the
  transaction it compares `config/*.json` against
  `home/config-derived-manifest.json`; a difference reports
  `derived_configs_modified` unless `--force` is given.
- Directory publication first uses Linux `renameat2` exchange/no-replace
  operations. Filesystems such as NFS can reject those flags with `EINVAL`; in
  that case refresh performs a lock-protected three-rename exchange and leaves
  snapshot/command-ledger evidence for `project reconcile` after a crash.
  A destination conflict remains fail-closed and is never silently replaced.
- Workspace-scoped `param set/unset/list/diff --workspace NAME` mutate
  `home/params.toml` through `cli/command_handlers/workspace_params.py`
  (records in `workspace_param_overrides`, suffix invalidation via
  `chipcompiler.engine.rerun`), and project-scoped `param` goes through
  `cli/command_handlers/param.py`.

## CLI Usage

For command-line automation and scripting, run CLI via Nix:

```bash
nix run . -- init gcd
nix run . -- project set design.rtl /path/to/gcd.v --project gcd
nix run . -- check --project gcd
nix run . -- run --project gcd
nix run . -- status --project gcd
nix run . -- log --project gcd
```

Or run through the active uv environment:

```bash
uv run ecc init gcd
uv run ecc project set design.rtl /path/to/gcd.v --project gcd
uv run ecc check --project gcd
uv run ecc run --project gcd
```

### Environment Doctor

`ecc doctor` probes the host environment (PDK, yosys incl. the slang frontend,
bundled ecc-tools/dreamplace, required sizer, optional klayout) and reports
pass/fail/skip per component with remediation hints. Only required failures
exit non-zero. `ecc run` performs the same probes for the tools the chosen
preset needs and fails fast with `env_not_ready` before creating a workspace:

```bash
uv run ecc doctor                  # outside a project, set a PDK environment variable for this probe
uv run ecc doctor --project gcd --plain
```

### PDK Path

`ecc pdk set-root DIR` saves an existing directory as an absolute path in
`ecc.toml` and reports missing content. With `[pdk] root` empty or absent,
the CLI uses the first nonempty variable in the order `ECC_PDK_ROOT`,
`CHIPCOMPILER_ICS55_PDK_ROOT`. `ecc pdk unset` returns to that selection.
Use `show` to check the source and `verify` to enforce the required profile.

```bash
uv run ecc pdk set-root ~/pdk/icsprout55-pdk
uv run ecc pdk show
uv run ecc pdk verify --profile standard
```

### Flow Preset Override

`ecc run --preset <name>` overrides `[flow] preset` for a single run without
editing `ecc.toml`. Valid names are auto-discovered from
`chipcompiler/rtl2gds/builder.py` (`rtl2gds | syn_sta | synthesis_lec`); the
`rtl2gds` preset is the full synthesis-to-harden chain (22 canonical steps;
LEC checks other than `post_route_lec` are inserted with `[flow] insert_steps`,
see [Skippable Flow Steps](#skippable-flow-steps);
Harden emits GDS + abstract LEF + timing LIB):

```bash
uv run ecc run --project gcd --preset rtl2gds
```

### Skippable Flow Steps

The default post-route sequence is `routing → filler → lvs → drc → antenna_check
→ post_route_lec → rcx → sta → power_analysis → emir → harden`. LVS, DRC and the
antenna checker check the filled layout before post-route equivalence checking;
RCX then provides the parasitics for
timing and power analysis. LEC, antenna_check and emir do not supply physical artifacts to later steps.
RCX bypasses antenna_check and the LEC proof; Harden bypasses emir, so an
advisory failure cannot leave downstream stages without physical inputs. This order applies to
newly created preset flows and canonical ranges; existing workspace ledgers and
explicit custom flows retain their stored order.

All physical signoff steps in this sequence, including LVS, DRC, antenna_check,
RCX, STA, power_analysis, EMIR, and Harden, load the filler output as their
physical design input. Their own DEF, Verilog, and database snapshots are
evidence or reports and do not become the next physical source. Post-route LEC
is the exception: it compares the synthesis netlist (or the declared golden
netlist) with the filler gate netlist.

The `antenna_check` step is report-only: it calls iMJ's `init_mj → check_antenna →
destroy_mj` and does not insert diodes. Antenna repair belongs to the filler
step, which runs iMJ `repair_antenna` right after filler insertion (sub-flow
stage `repair antenna`, result in `NN_filler_ecc/data/mj/antenna_repairer/`) so
LVS, DRC and the antenna check all verify the repaired layout. A repair that
does not complete is a warning checklist item (`quality.antenna.repair`) and
never stops the flow on its own: the antenna check then reports what remains.
The antenna check's native report is
`NN_antenna_check_ecc/data/mj/antenna_checker/antenna_check.rpt`, copied unchanged to
`NN_antenna_check_ecc/report/antenna_check.rpt`. Violations, native failure and missing reports do not stop the surrounding flow.
A failed invocation keeps its `Incomplete` execution state. Both antenna_check and
emir appear as nonblocking attention items in home and step checklists, including
after successful execution, since their reports and coverage need manual review. Step `Success` means the check
invocation and report publication completed, not a clean-design verdict: absent
LEF antenna rules or gate-area annotations can leave the check without coverage.
Inspect the native log and report together. No separate antenna JSON is needed.

The EMIR stage consumes `NN_power_analysis_ecc/data/pw/power_reporter/instance_power.tsv`
and the filler physical database. Set `emir.technology_file_path` to the absolute
path of a process technology file using `ecc param set` or `[params.emir]` in
`ecc.toml`. Use `--workspace NAME` for an existing workspace. Both CLI preflight
and the EMIR worker reject missing files and the legacy workspace copy at
`config/ics55_synthetic.tech`. The checklist warns under
`quality.emir.technology` for the synthetic fixture and under
`quality.emir.supply_coverage` while
`emir.allow_unmapped_pg_pins` enables the exploratory mode. Supply sources come from iFP's
`NN_post_floorplan_ecc/data/fp/pdn_generator/power.ploc`, passed as `ploc_file_path`
without enabling `add_ploc_from_top_def`. These are ideal sources at PDN stripe
intersections, not a package/pad model. For a continuation workspace that
imports a floorplanned design without the upstream PDN step, set
`emir.ploc_file_path` to that design's existing PLOC using `ecc param set`
(`--workspace NAME` for an existing workspace). This optional external-input
path takes precedence over upstream lookup; empty preserves normal flow
behavior. It is passed unchanged, not copied, and must be an absolute path
outside EMIR's output directory. Native outputs go to `NN_emir_ecc/data/emir/`;
after a successful save, every file under `data/emir/emir_reporter/` is published
to `NN_emir_ecc/report/`, where the GUI discovers step reports. Publication failure
is logged without changing the save result.

For exploratory analysis only, `ecc param set emir.allow_unmapped_pg_pins true
--project <project> --workspace <name>` allows individual PG pins without graph
contacts. The default remains strict. Currents are omitted only on the missing
contact's net, never reassigned. Review `report/supply_coverage.tsv` and
`report/supply_coverage.rpt` for the missing power/return contacts and current
totals. IR/EM report headers identify this mode; execution success is not
full-chip signoff. Logical DEF connection, voltage and solver checks still apply.

Flow tests can explicitly select `test/fixtures/emir/ics55_synthetic.tech` by
absolute path. Its resistance and EM limits are synthetic. Use the results
only to verify execution and data handoff.

Post-route netlist ECO edits are applied declaratively by
`chipcompiler/tools/ecc/eco.py`: one `InsertBuffer` cuts a net so the driver
feeds a new buffer and every load — instance pins and IO pins alike — moves to
the buffer output, one pin per call, through the idb ECO primitives
(`connect_pin_to_net` moves a pin off its old net). The whole plan is
validated through the read-only `validate_buffer_insert` API. Load the design
and its Liberty libraries first: the buffer must be non-inverting and its
declared pins must match LEF and Liberty. The new net names and the buffer
instance name must be free, and the declared driver must uniquely drive the
cut net. If a native call refuses or raises mid-edit, cleanup attempts to restore
the original connections and remove the new objects. Retry on the same design
only after a complete rollback. A refusal that rolled back fully raises
`EcoApplyError`; one whose rollback left work undone raises
`EcoRollbackIncomplete` (a subclass of `EcoApplyError`) carrying those steps
on `.undone` and chaining the original failure, so callers can tell the two
apart by type rather than by matching the message. A cut net may
still carry pins: reload a known-good design before retrying. This engine is
the building block for an ECO flow step and CLI surface; scan insertion (DFT)
is not implemented.

Any step of the rtl2gds chain can be excluded from a workspace at creation
time, not only the three optional steps — placement-parasitic optimization
(`diff_opt`), the post-route LEC (`post_route_lec`), and timing optimization
(`timing_optimization`). Skipped
steps never enter the workspace's execution ledger — their inputs fall through to the previous
retained step, and no step directory is created for them. State-machine,
resume/rerun semantics are unchanged, and existing ledgers are never
re-filtered: changing the policy later cannot insert or remove steps in a
created workspace.

The policy is declared on two surfaces, with the common precedence
(ecc.toml overrides the project.json base, like every other key):

1. `ecc.toml` → `[flow] skip_steps` (project level; an explicit
   declaration — including an empty list — wins over the workspace entry),
2. `project.json` → `workspaces[].skip_steps` (per-workspace base layer),
3. code default `("diff_opt",)` when neither declares the key.

When both surfaces declare the policy with different effective values,
`ecc run`/`ecc check` emit a `skip_steps_shadowed` warning naming the
winning source.

An explicit `skip_steps = []` runs every step, `diff_opt` included.
Entries are canonical step names (e.g. `post_route_lec`, `synthesis`,
`cts`, `timing_optimization`) validated against the steps of the chain;
unknown names are rejected. `lec` is no chain step any more: `resolve_skip_steps`
drops it, so existing files that list it keep loading. A project.json skip
policy may still name `lec`: `manifest_flow.manifest_synthesis_lec` turns a
workspace entry whose declared policy keeps `lec` into the insertion
`lec@synthesis`. A project.json range uses flow step names and may be bounded
by an inserted step; a range bounded by `lec@synthesis` is bounded by
`synthesis` plus that insertion (`manifest_flow.entry_flow_config`).

Whether a selection can run is decided by step capabilities — each step's
required design data, optional design data, and what it provides
(`plan_flow` in `chipcompiler/data/flow/plan.py`, checked by `check_flow` in
`chipcompiler/data/flow/check.py`):

- An enabled step that lacks required design data is a configuration error;
  `ecc check`, `ecc run`, and workspace creation reject it with a fix hint
  naming the disabled steps to re-enable, e.g. skipping `legalization` and
  `timing_optimization` gives
  `routing requires legal; enable timing_optimization or legalization`.
- A step that lacks only optional data runs with degraded results and is
  reported as a `flow_step_degraded` warning, e.g. skipping `cts` warns
  `route runs with degraded results without clock_tree; enable CTS` (likewise
  sta, power_analysis, Harden). Routing/STA after a skipped CTS use the
  pre-CTS (ideal clock) timing constraints.
- The preset's final step is the flow target and cannot be skipped (Harden
  for `rtl2gds`, Synthesis for `syn_sta`); neither can an explicit range start
  (`params.toml [flow] start`, `ecc run --from`, `project.json` `start_step`).
  A preset's first step may be skipped: skipping `synthesis`
  enters the run at `pre_floorplan` with the declared `[design] netlist`
  (postSynthesis input mode); the entry step's inputs are checked as before.
- Skipping a signoff checker (drc, lvs, sta) means no signoff evidence:
  `ecc signoff check` reports that gate as `unknown`, never pass.

`[flow] insert_steps` (`["lec@cts"]`) inserts an LEC after a design-building
step, any of `rtl2gds.lec_insert_anchors()` (`synthesis` .. `routing`). LEC
is the only entry of `data.types.INSERTABLE_FLOW_STEPS`: it changes nothing,
provides nothing, and `FlowInputResolver` already skips LEC records, so the
chain after it is unchanged. Other steps are not insertable: the capability
check (`data/flow/check.py`) never takes design data away, so a second
netlist-changing step after `routing` would pass the check while breaking the
routing, and the tool wrappers branch on the step name. An inserted step's
ledger name is `lec@<step>` (`rtl2gds.inserted_step_name`
/ `parse_inserted_step`), unique per step, so every name-keyed layer (ledger,
`req.json` upstream links, `--from/--only`, the snapshot) keeps working;
`flow_step_policy` resolves it to the `lec` policy. The insertion is applied
after skip filtering and after range slicing (`rtl2gds.insert_flow_steps`), on
every ledger-building path (`build_dynamic_flow_data`, the fresh-run seed in
`run_prepare.py`, the reconcile target, `workspace_reset`), so an inserted step
exists exactly when its step does; `rerun._through_index` and the derived range
keep it with its step. `EngineFlow.create_step_workspaces` wires the golden:
`lec@synthesis` gets the RTL Synthesis read (`tools.yosys.builder.synthesis_rtl`:
the filelist, else the RTL file), every other inserted LEC the `post_route_lec`
golden. `tools.kepler_formal.builder.checks_rtl` selects kepler-formal's SEC
config (`format: sv2v`, `verification: sec`) for `lec@synthesis`. The RTL goes in
as `sv_design1_flist` through a generated `data/rtl.f`
(`sec_rtl_filelist_text`): `+define+SYNTHESIS`, as Synthesis reads it, then the
RTL file or `-F <filelist>`, so the filelist's relative sources and `+incdir+`
resolve against its own directory, not the step directory kepler-formal runs
in. The runner reads the RTL as is and accepts SEC's dual-rail proof wording (`No binary-defined difference was
found.`). The `synthesis_lec` preset builds `synthesis` + `lec@synthesis`. It travels with `skip_steps` and
`lec_engine` in `workspace_config.FLOW_POLICY_KEYS`, so it is part of the
persisted flow target (`home/params.toml` `_flow`) and of the mismatch check.
ECOS Studio does not know inserted step names yet (`flowStepRegistry.ts`
normalizes an unknown step to `Synth`).

`ecc flow status` shows the selection as a table and checks it
(`--enable`/`--disable`/`--insert`/`--remove` try one without writing
`ecc.toml`). Its `flow_step` records carry `stage`, `slot`, `label`,
`parallel_with`, `after`, `needs`, `check` and `inserted` besides the step's
capabilities; the user guide (`ecc flow status`) defines them. `ecc flow edit`
picks the steps in a terminal checkbox list (`i` inserts an LEC; or applies
`--enable`/`--disable`/`--insert`/`--remove` and `--max-parallel-steps N`) and,
once confirmed (or with `--yes`), writes `[flow]` `preset`, `lec_engine`,
`skip_steps` and `max_parallel_steps` explicitly, plus `insert_steps` when an
LEC is inserted. Like
`ecc param`, both read the selection from `ecc.toml`. `ecc init` writes:

```toml
[flow]
# preset: rtl2gds | syn_sta | synthesis_lec
preset = "rtl2gds"
# lec_engine: kepler_formal
lec_engine = "kepler_formal"
# Steps the run skips. `ecc flow status` lists the steps and checks a selection;
# `ecc flow edit` picks them in a checkbox list and rewrites this section.
skip_steps = ["diff_opt"]
```

`[flow] max_parallel_steps` (positive integer, default
`DEFAULT_MAX_PARALLEL_STEPS` = 4; `ecc init` does not write it) is not part of
the selection: `ecc run` applies it to `EngineFlow.max_parallel_steps` on fresh,
resumed and `--from` runs, as the cap on independent analysis steps of one
stage that run at once (`1`: one at a time; the engine's memory throttle can
lower it further). It is never stored in a workspace, so it never makes an
existing workspace count as a different selection (the
`workspace_flow_mismatch` check ignores it). `flow status` shows it in the `flow_status` summary and the legend,
`ecc config` as `flow.max_parallel_steps`.

In the engine, `EngineFlow.run_steps` runs every selection wave by wave through
`chipcompiler/engine/wave.py::run_wave`, one failure policy for one worker or
several: outcomes stay paired with their steps in flow order, a blocking
failure or an exception stops queued steps before they start, every started
step is waited for before an exception propagates, and Ctrl-C interrupts the
running steps before the wave waits for them. Sibling steps share a
`WaveObserver` (`chipcompiler/engine/observers.py`) whose callbacks run under
the ledger lock, and `EngineFlow.run_step` persists a terminal state, publishes
its completion (the snapshot commit) and rolls back a failed commit in one
ledger transaction, so the ledger lock is the only lock to order.

### Reports

`ecc report tuning` and the compatibility alias `ecc report quality` share
`chipcompiler.cli.command_handlers.quality.review` and read committed evidence
through `chipcompiler.analysis.quality`. Both preserve the
`[0].quality` JSON payload. The project tuning view uses `quality.tuning`
for the next experiment. QoR and signoff retain their own decisions.
See [project tuning](guides/project-tuning.en.md) or `ecc doc tuning` for
preview, resource and index behavior.

`ecc param show KEY --json`, `ecc param list --all --json` and `parameters.records`
share parameter support metadata. After updating the `ecc-tools` gitlink, run
`python scripts/parameter_capabilities.py` in a source checkout with the submodule
available. Review the iRT JSON entry point and native configuration reads,
then commit the generated `chipcompiler/data/config_params/irt.py` with the new
revision. Keep source compatibility, runtime consumption and measured gains separate.

`ecc report qor --compare` adds a workspace delta to the [QoR report](guides/ecc-qor-ref.en.md).
The V5 extensions retain schema 3 and the `qor-v4` engine identifier.

`ecc report qor` delegates to the canonical QoR V5 Engine in
`chipcompiler.analysis.qor`. The v7 Engineering Snapshot carries metric evidence in `qorAssessment` and the workspace scoring projection in `qorSnapshotExtension`.
`ecc report checklist` renders the signoff checklist status, and `ecc report
summary` writes the GUI-parity text design summary. All three write to
`<workspace>/signoff/` by default and accept `-o` plus the usual
`--project` plus an optional managed `--workspace NAME` selector:

```bash
uv run ecc report qor --project gcd
uv run ecc report checklist --project gcd --workspace default
uv run ecc report summary --project gcd
```

### Signoff

After a completed flow, inspect and export the signoff package:

```bash
uv run ecc signoff inspect --project gcd       # readiness review (blocked still exits 0)
uv run ecc signoff export -o gcd.tar.gz --project gcd [--include-debug]
```

`inspect`/`export` refresh step analysis first (same as the GUI). They use the
selected project and its managed `--workspace NAME`; a single active workspace
is selected automatically.

The project config is the CLI input surface:

```toml
[design]
name = "gcd"
top = "gcd"
rtl = ["/path/to/gcd.v"]
sdc = "timing_constraints_template.tcl" # five-field template generated by ecc init
# Optional input declarations for non-RTL entry ranges:
# netlist = "inputs/gcd.v"
# golden_netlist = "inputs/gcd-golden.v"
# def = "inputs/gcd.def"
# spef = "inputs/gcd.spef"

[pdk]
name = "ics55"
root = "/path/to/ics55"

[flow]
preset = "rtl2gds" # rtl2gds | syn_sta | synthesis_lec
# Optional: skip_steps = ["diff_opt"] (default); any chain step may be
# listed (check with `ecc flow status`); [] runs everything
```

For filelist mode, set `design.rtl` to a single filelist path, for example
`rtl = ["rtl/filelist.f"]`. Multiple RTL sources should be listed in the
filelist rather than as multiple `design.rtl` entries.

## Runtime Resolution

### Yosys

Resolution priority in `chipcompiler/tools/yosys/utility.py`:

1. Bundled runtime through `CHIPCOMPILER_OSS_CAD_DIR`.
2. System PATH through `yosys`.

Runtime handling:

- `get_yosys_command()` performs side-effect-free detection.
- `get_yosys_runtime()` returns `(command, env)` for subprocess use.
- `check_slang_support()` runs the preflight slang check: it first probes the
  builtin frontend (`yosys -p "help read_slang"`), then falls back to
  `yosys -p "plugin -i slang"` for older plugin-based builds.

Use the [signed 9T snapshot workflow](../README.md#installation) to set up
the managed backend. Run `ecosup exec --profile cli -- ecc doctor` to inspect
the tools in that environment. For a manual installation, set the path to
the OSS CAD Suite directory.

```bash
export CHIPCOMPILER_OSS_CAD_DIR=/path/to/oss-cad-suite
```

### Kepler Formal (LEC engine)

Every LEC step (inserted `lec@<step>` checks and `post_route_lec`) runs the
kepler-formal equivalence checker
(Apache-2.0 first-party code, invoked as a separate process). Resolution priority in
`chipcompiler/tools/kepler_formal/utility.py`:

1. Release root through `CHIPCOMPILER_KEPLER_FORMAL_ROOT` (root-level
   `kepler-formal` launcher, then `bin/kepler-formal`).
2. System PATH through `kepler-formal`.

Upstream `keplertech/kepler-formal` relicensed first-party code under
**Apache-2.0** on 2026-09-14 in [a6577824](https://github.com/keplertech/kepler-formal/commit/a6577824).
On 2026-12-04 [252f7172](https://github.com/keplertech/kepler-formal/commit/252f7172)
moved the remaining `regress/*` CNF benchmarks to Apache-2.0 and removed
`LICENSES/GPL-3.0-only.txt`. Check that the distribution fork includes the
second change. Older checkouts can still label those benchmarks GPL-only.

Audit each pinned dependency and the linked binary before redistribution.
For example, the `f025fa2` checkout has Apache-2.0 in naja (`1d33c24`) and
MIT notices in kissat (`8af8e56`), cadical (`7b99c07`) and yaml-cpp (`a83cd31`).
Glucose (`7f887ab`) has a top-level MIT license, but
[`core/Solver.cc`](https://github.com/audemard/glucose/blob/7f887abba7cf13636a5ac2d28653668a20a91b25/core/Solver.cc)
also carries a competition-use condition for the parallel implementation.
Reconcile the source headers with the actual objects linked, confirm terms with
the maintainers and compliance owner, and inventory dynamic system libraries.
Record versions, notices and source provenance in the release SBOM.

For a manual build, follow the upstream
[build instructions](https://github.com/keplertech/kepler-formal#build-instructions).

```bash
git clone --recurse-submodules https://github.com/keplertech/kepler-formal.git
cd kepler-formal
sudo apt-get install g++ cmake ninja-build bison flex pkg-config \
  libcapnp-dev libtbb-dev libboost-iostreams-dev zlib1g-dev
cmake -B build -GNinja -DCMAKE_BUILD_TYPE=Release -DPYTHON_INTERFACE=OFF
cmake --build build -j "$(nproc)"
export CHIPCOMPILER_KEPLER_FORMAL_ROOT="$PWD/build/src"   # provides bin/kepler-formal
ecc doctor   # kepler-formal should report pass
```

ECOS Studio detects a Resource Manager installation of kepler-formal and
exports `CHIPCOMPILER_KEPLER_FORMAL_ROOT` for the ECC sidecar automatically;
the env var above is the CLI-only equivalent. Verdict parsing relies on the
tool's stdout evidence (`No difference was found.`, or for SEC
`No binary-defined difference was found.`); upgrading kepler-formal requires
rerunning the LEC integration tests, because the tool exits 0 even for an
unequal netlist pair.

### KLayout distribution audit

The [klayout 0.30.2 Python distribution](https://pypi.org/project/klayout/0.30.2/)
declares **GPL-3.0-or-later**. PyInstaller bundles it, and
[`gds_merge.py`](../chipcompiler/tools/ecc/gds_merge.py) and the post-harden
physical signoff modules (GDS DRC/LVS) import `klayout.db` in-process. Changing
the thumbnail renderer alone leaves that dependency in the bundle.

Before distribution, inventory bundled Python and native libraries, review the
in-process integration with the compliance owner, and archive notices, license
texts and matching build sources. For network distribution, review applicable
[GPLv3 section 6(d)](https://www.gnu.org/licenses/gpl-3.0.html#section6)
Corresponding Source access and retention with counsel. Track an independent
C++ or Rust GDS merger as the decoupling path. Compare hierarchy, cell naming,
layers, units and geometry against the existing merger, rerun the GCD Harden
flow and inspect the frozen import graph before dropping KLayout.

### LEC Engine (`lec_engine`)

kepler-formal is the only LEC engine; `[flow] lec_engine` accepts
`kepler_formal`, its default, and stays a declared key so existing files and
the persisted flow target keep their shape. The Yosys (`yosys_lec`) and dual
(`lec_dual`) engines were removed: a ledger that records one of them no longer
matches its target (`flow_mismatch`) and the workspace must be recreated.

`lec@synthesis` checks the synthesized netlist against the RTL with
kepler-formal's SEC (its SystemVerilog front end accepts RTL only for
sequential equivalence). No reset sequence is applied. Its strength depends on
kepler-formal: on `gcd`, SEC under the default dual-rail encoding proved three
hand-made RTL mutations equivalent to the netlist of the correct RTL (one
inverted the 16-bit `resp_msg` output) while catching the same inversion made
in the netlist; `--sec-encoding binary` caught two of the three. A small
registered design's mutations were caught. Keep that in mind before treating a
pass as signoff evidence, and recheck when kepler-formal is upgraded.


### Sizer

Sizer integration expects the external
[`ecc-sizer`](https://github.com/openecos-projects/ecc-sizer) repository to be
built separately. Clone it outside the ECC repository:

```bash
git clone --recursive https://github.com/openecos-projects/ecc-sizer /path/to/ecc-sizer
cd /path/to/ecc-sizer
git submodule update --init --recursive
```

Build Sizer with its own development environment:

```bash
nix develop
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --target Sizer -j "$(nproc)"
```

The executable is expected at:

```text
/path/to/ecc-sizer/build/src/Sizer
```

For ECC development, add the executable directory to PATH before running flows
or tests:

```bash
export PATH=/path/to/ecc-sizer/build/src:$PATH
which Sizer
```

The command name is case-sensitive on Linux. Current ECC detection looks for
`Sizer`, then discovers the Sizer runtime root by walking upward from that
binary and checking for `src/sizer_os.tcl`. If the executable is provided
through a wrapper that does not live under the Sizer checkout, also set:

```bash
export CHIPCOMPILER_ECC_SIZER_ROOT=/path/to/ecc-sizer
```

For the ICS55 GCD tool integration test:

```bash
nix develop
export PATH=/path/to/ecc-sizer/build/src:$PATH
export ECC_PDK_ROOT=/path/to/ics55-pdk
.venv/bin/python -m pytest test/integration/test_rtl2gds_flow.py::test_ics55_gcd -q -s
```

### PDK

The [managed 9T setup](../README.md#installation) selects `ics55-9t-standard`.
Run `ecc pdk verify --profile standard --json` for the default installation,
or `ecc pdk verify --profile auto --json` to identify a local tree.
The [9T validation guide](pdk.md#9t-installation-validation) describes
`lite`, `standard`, `full` and the optional CCS packages.

See [PDK Selection and Configuration](pdk.md) for `ECC_PDK_ROOT`, the
ICS55 v2 (9T) layout, the `VERSION` marker and point-tool
`configs/defaults` + `configs/pdk/<variant>` overrides.

```sh
ecc init demo
ecc pdk set-root /path/to/pdk --project demo
ecc pdk verify --profile standard --project demo
```

## Common Workflows

### Debug Flow Step

1. Check `workspace_step.logs/` for tool output.
2. Inspect `workspace_step.config/` for configs.
3. Verify `workspace_step.input/` files.
4. Reproduce or continue the failure in place with the project and managed
   workspace name:

```bash
project=/path/to/project
workspace=default

# Resume from the first non-successful step (default when no selector is given).
.venv/bin/ecc run --project "$project" --workspace "$workspace"
.venv/bin/ecc run --project "$project" --workspace "$workspace" --resume

# Re-execute the inclusive CTS-to-route range in the persisted flow.
.venv/bin/ecc run --project "$project" --workspace "$workspace" --from cts --to routing

# Run exactly one step; add --force if it already succeeded.
.venv/bin/ecc run --project "$project" --workspace "$workspace" --only placement
.venv/bin/ecc run --project "$project" --workspace "$workspace" --only placement --force
```

`--resume`, `--only`, and a range are mutually exclusive, and `--force` is
only valid with `--only`. `--workspace` can be combined with `--project`;
new ranges cannot be combined with `--overwrite`. Step names are the canonical
flow step names (`StepEnum` values).

Workspace mode mutates the workspace in place: each executed step's `output/`
is replaced, and steps downstream of a re-executed step are marked `Unstart`
so a later resume re-runs them. Rerunning a step regenerates
`workspace/config/*.json` from `home/params.toml`, so adjust parameters
instead of hand-editing generated configs; keep a copy of a reported workspace
if it must stay immutable.

For Python-level debugging, invoke the same CLI module directly:

```bash
.venv/bin/python -m chipcompiler.cli.main run \
  --workspace "$workspace" \
  --only placement \
  --force
```

### Modify Flow Sequence

1. Edit `EngineFlow.build_default_steps()` or use `add_step()`.
2. Persist with `flow.save()` to `workspace.flow.json`.
3. Run with `flow.run_steps()`; successful steps are skipped.
4. Use `clear_states()` to re-run.

## Conventions

Contributor conventions are not repeated here; they live in
[AGENTS.md](../AGENTS.md) (behavioral guidelines, test placement, module
size, gotchas) and [review-guidelines.md](review-guidelines.md) (review
standards).

## Related Documentation

- [Examples](examples/) - Example projects and CLI usage
- [中文开发指南](development.cn.md)
