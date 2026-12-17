# GCD Flow Examples

## Installation

Ensure you have installed ECC as described in the **[README](../../../README.md#installation)**.

## Usage Example

Refer to the complete example script: **[ics55flow.py](ics55flow.py)**.

You can run the example directly:

```bash
python3 docs/examples/gcd/ics55flow.py
```

## Detailed Explanation

Before we start, we need to set up the workspace. Below is the code snippet to generate parameters for the GCD example using the [ICS55 PDK](https://github.com/openecos-projects/icsprout55-pdk):

```python
from chipcompiler.data import get_pdk
from chipcompiler.data import get_design_parameters

# Setup paths
workspace_dir = "./gcd_workspace"
input_verilog = "./docs/examples/gcd/gcd.v"

# Load PDK and design parameters
# Set ECC_PDK_ROOT to an extracted ICS55 PDK with its Liberty and GDS views.
pdk = get_pdk("ics55")
parameters = get_design_parameters("ics55", "gcd")
```

We use below python code to generate the workspace:

```python
from chipcompiler.data import create_workspace, get_pdk, StepEnum, StateEnum

workspace = create_workspace(
    directory=workspace_dir,
    origin_def="",
    origin_verilog=input_verilog,
    pdk=pdk,
    parameters=parameters,
)
# Use `load_workspace` to resume from existing workspace
# workspace = load_workspace(directory=workspace_dir)
```

After adding the steps and calling `create_step_workspaces()` below, the single-source workspace has the following layout. `create_workspace`
copies the RTL basename into `origin/` and does not create an implicit
`origin/rtl/` directory. This is separate from the project source layout
created by `ecc init`, which still includes `<project>/rtl/`.

```
gcd_workspace/
├── home/
│   ├── flow.json          # Flow state file
│   ├── params.toml        # Workspace configuration (parameters, flow target)
│   └── checklist.json     # Checklist state
├── 06_cts_ecc                # CTS step workspace
│   ├── analysis    # Analysis files extract from metrics
│   ├── data        # Data files that generated during the step
│   ├── feature     # Metrics feature files
│   ├── log         # Each step log files
│   ├── output      # Output artifacts
│   ├── report      # Reports generated during the step
│   └── script      # Step scripts
├── config/                # Workspace-level tool configuration files
├── 09_filler_ecc
│   ...
│   └── script
├── 07_legalization_dreamplace
│   ...
│   └── script
├── log
│   └── gcd.xxxx-01-22_16-05-25 # Global log file
├── 03_macro_placement_ecc
│   ...
│   └── script
├── origin
│   ├── pre_CTS/
│   ├── post_CTS/
│   └── gcd.v              # RTL source file
├── 05_placement_dreamplace
│   ...
│   └── script
├── 04_post_floorplan_ecc
│   ...
│   └── script
├── 02_pre_floorplan_ecc
│   ...
│   └── script
├── 08_routing_ecc
│   ...
│   └── script
└── 01_synthesis_yosys
    ...
    └── script
```

Then we can set up the flow engine, add steps, create step workspaces, and run the steps as follows:
```python
from chipcompiler.data import StepEnum, StateEnum
from chipcompiler.engine import EngineFlow

engine_flow = EngineFlow(workspace=workspace)
if not engine_flow.has_init():
    # Use `add_step` to add steps to the flow
    engine_flow.add_step(step=StepEnum.SYNTHESIS, tool="yosys", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.PRE_FLOORPLAN, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.MACRO_PLACEMENT, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.POST_FLOORPLAN, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.PLACEMENT, tool="dreamplace", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.CTS, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.LEGALIZATION, tool="dreamplace", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.ROUTING, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.FILLER, tool="ecc", state=StateEnum.Unstart)

# Create step workspaces and run
engine_flow.create_step_workspaces()
if not engine_flow.run_steps():
    raise SystemExit(1)
```

The flow we defined is:

```mermaid
graph LR
    A[synthesis<br/>Yosys] --> B[pre_floorplan<br/>ECC-Tools]
    B --> C[macro_placement<br/>ECC-Tools]
    C --> D[post_floorplan<br/>ECC-Tools]
    D --> E[placement<br/>DreamPlace]
    E --> F[cts<br/>ECC-Tools]
    F --> G[legalization<br/>DreamPlace]
    G --> H[routing<br/>ECC-Tools]
    H --> I[filler<br/>ECC-Tools]
```

This custom flow runs `macro_placement` as step 03 with tool `ecc`. Inserting
`lec@synthesis` as in the tutorial makes it `04_macro_placement_ecc/`.
GCD has no hard macros. On designs that do, native C++ iFP performs analytical,
DRC-aware placement on the CPU by default, without a GPU or DreamPlace. Select
DreamPlace with `macro.engine = "dreamplace"`. A non-empty `macro.placements`
list from `ecc macro`, Chip Viewer or `ecc.toml` bypasses automatic placement.
`post_floorplan` uses the configured halo and blockage settings. Standard-cell
placement and legalization in this example use DreamPlace.

Then the flow engine will execute the steps sequentially, and you can check the logs and outputs in each step workspace.

This example defines a custom flow ending at filler. The full default `rtl2gds`
preset continues with `lvs → drc → antenna_check → post_route_lec → rcx → sta →
power_analysis → emir → harden`. Antenna checking is report-only; inspect
`antenna_check_ecc/report/antenna_check.rpt` and the native log for rule coverage.
EMIR requires the technology file in `config/emir_ecc.json`.
Existing custom flows keep their explicitly selected order.

## Using Filelist

Instead of specifying a single RTL file, you can use a **filelist** to specify multiple source files and include directories. This is useful for complex projects with multiple RTL modules.

### Filelist Format

A filelist is a text file (typically with `.f` extension) that specifies multiple RTL source files and include directories for synthesis.

Example `filelist.f`:
```
# RTL source files
rtl/gcd.v
rtl/gcd_pkg.v
rtl/utils.v

# Include directories for Verilog `include directives (.vh header files)
+incdir+rtl/include
+incdir+rtl/common

# Paths with spaces need quotes
"rtl/special modules/module.v"
```

**Supported syntax:**
- **Multiple source files**: List each `.v` file on a separate line
- **Comments**: Use `#` or `//` for full-line or inline comments
- **Include directories**: `+incdir+<path>` - copies all files in these directories to workspace
- **Quoted paths**: Support for paths with spaces: `"path with spaces/file.v"`
- **Relative/absolute paths**: Both are supported; absolute source paths are rebased to basenames and duplicate basenames are disambiguated
- **Nested structures**: Directory hierarchy in relative entries is preserved; ECC does not add an implicit `rtl/` directory

### Creating a Workspace with Filelist

Use the `input_filelist` parameter when creating a workspace:

```python
from chipcompiler.data import create_workspace, get_pdk
from chipcompiler.data import get_design_parameters

# Setup paths
workspace_dir = "./gcd_workspace_with_filelist"
input_filelist = "./docs/examples/gcd/filelist.f"

# Load PDK and design parameters
pdk = get_pdk("ics55")
parameters = get_design_parameters("ics55", "gcd")

# Create workspace with filelist
workspace = create_workspace(
    directory=workspace_dir,
    origin_def="",
    origin_verilog="",  # Not needed when using filelist
    pdk=pdk,
    parameters=parameters,
    input_filelist=input_filelist,  # Provide filelist instead of single file
)
```

When you provide a filelist, the files referenced in the filelist will be processed as follows:
1. **File copying**: All files referenced in the filelist are automatically copied to the workspace
2. **Include directories**: Files in `+incdir+` directories are also copied
3. **Directory structure**: Relative entry paths are preserved; bare filenames and absolute source paths are placed directly under `origin/`
4. **Deduplication**: Files listed in both filelist and `+incdir+` are copied only once

The copied files will be organized in `workspace/origin/` according to their
filelist entry paths. The bundled example uses the bare entry `gcd.v`, so its
RTL file is placed directly under `origin/`:
```
gcd_workspace_with_filelist/
├── origin/
│   ├── filelist.f        # Copied filelist
│   ├── gcd.v             # RTL source file referenced by the filelist
│   ├── pre_CTS/
│   └── post_CTS/
└── ...
```

All files in `+incdir+` directories (typically `.vh` header files) are copied to the workspace, enabling the Verilog synthesis tool to resolve `include statements without path modifications.
