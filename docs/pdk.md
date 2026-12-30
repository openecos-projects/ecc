# PDK selection and configuration

CLI projects select a PDK by name and root in `ecc.toml`. The Python API also accepts an external JSON description through `get_pdk(..., pdk_config=...)`.

## Root and release

`ecc init` creates an `ics55` project with `root = ""` in `[pdk]`. The project
uses a nonempty `root` from `ecc.toml` first. Otherwise the CLI takes the
first nonempty environment variable in this order.

1. `ECC_PDK_ROOT` (set by `ecosup exec` in a managed 9T environment)
2. `CHIPCOMPILER_ICS55_PDK_ROOT`

If the first nonempty variable points to an invalid directory, fix or unset
it. `ecc pdk set-root DIR` saves an existing directory as an absolute path,
even if the installation is incomplete. `ecc pdk unset` removes the project
setting and returns to environment selection.

`ecc pdk show` reports the selected directory, its source and a contents
check. `ecc pdk verify` exits 1 on a failed check. Outside a project both
commands read the environment directly. With no root selected, they report
`pdk_root_unavailable`. Use `ecc pdk verify --root DIR` to check a directory
independently of the project, its overrides and the environment.

With `--root` or outside a project, ECC infers the family from the selected
directory. A `libs.ref/sg13g2_stdcell/` directory selects `sg13g2`. Otherwise
ECC selects `ics55`. Use `ecc pdk verify --root DIR --pdk ics55` to select the
family explicitly.

The Python API has a source-tree fallback. Calling `get_pdk("ics55")` with
no explicit root uses `ECC_PDK_ROOT` if set, then
`<ecc checkout>/../pdk/icsprout55-pdk`. To use this checkout for CLI projects,
install the extracted Liberty and GDS views and select its path explicitly.

- For ICS55, ECC supports only the mainline v2 (9T) layout. If present,
  `<root>/VERSION` must contain `ics55-v2`. Unmarked local trees use the same
  9T paths and checks. The built-in `ics55` PDK uses `ics55-v2` for
  `PDK.config_variant`.
- In an external ICS55 JSON description, omit `version` or set it to `"v2"`.
  `get_pdk()` also accepts `"ics55-v2"`, a v2 release identifier or a full
  source commit hash. These identifiers all select the same 9T tool configs.
- Manual selections, stored database inputs and STA paths under `IP/STD_cell/`
  and `IP/IO/` must follow the mainline directory layout. External macro
  views can still be supplied separately. Recreate a workspace with fresh
  9T inputs if its saved library paths point to another process.
- A new workspace records the resolved absolute path in `home/params.toml`.
  An existing built-in PDK workspace missing that path stops with
  `pdk_root_not_persisted`. Verify the project root before rebuilding the
  workspace with `ecc run --overwrite`.

## 9T installation validation

`chipcompiler/data/pdk/profiles.py` defines the package dependencies and exact
Liberty paths. The synthesis input remains MAX. Verification checks the
technology and cell LEFs, four GDS groups (five files), RCX process files
and capacitance tables, and all three Vt libraries for each required corner.

| Option | Required NLDM corners |
|---|---|
| `--profile lite` | MAX `ss_v1p08_125c`, TYP `tt_v1p2_25c`, MIN `ff_v1p32_-40c` |
| `--profile standard` (default) | Lite plus WCL `ss_v1p08_-40c` and ML `ff_v1p32_125c` |
| `--profile full` | Standard plus 11 voltage and temperature corners (48 files total) |
| `--profile auto` | At least lite, reporting the highest complete profile |

`ecc pdk verify --root DIR --json` reports the selected root followed by a
verification record. ECC checks installed 9T NLDM and GDS files against
`sha256/release-files.sha256` and CCS libraries against
`sha256/release-ccs-lib-files.sha256`. Paths in both manifests are relative to
the PDK root. Files with missing or mismatched checksums appear in
`invalid_files`, including installed CCS libraries when the CCS manifest is absent.

ECC also accepts the combined `release-files.sha256` from earlier v2 packages at the PDK root.
Verification fails if the two layouts coexist, the CCS manifest appears alone,
an entry is malformed, or a path appears more than once. Unmanaged trees with
no manifests get structural checks only. Release packaging must always validate
every derived file against the upstream checksums. The v2 base plus seven
supplemental archives resolve to full.

`detected_pdk_profile` describes NLDM coverage. `available_corners` includes
only complete Vt triples. Optional CCS packages are grouped by Vt and process.
`available_ccs_packages` lists complete groups and `detected_pdk_extensions`
includes `ics55-9t-ccs` when all nine are present. A partially populated
package fails verification. A project that selects extra signoff libraries
also needs those files. Check `missing_files`, `missing_pdk_tier` and
`install_hint` on failure. For a [verified 9T snapshot](../README.md#install-a-signed-9t-snapshot),
use the suggested `ecosup pdk add` command to extend the managed installation.
For an external checkout, extract the missing archives in that checkout.
For example, adding `standard` supplies WCL and ML, `extra` adds low-voltage
and 85 °C models, and `ccs` adds current-source models.

## Point-tool configs

Each point tool owns its own config tree instead of a shared profile:

```
chipcompiler/tools/<tool>/configs/
  defaults/<name>.json          # complete, PDK-neutral
  pdk/<pdk.config_variant>/<name>.json   # sparse override, shipped with ECC
<pdk root>/ecc-configs/<tool>/<name>.json   # sparse override, shipped with the PDK
```

`chipcompiler.data.workspace.tool_configs.tool_config(configs_dir, name, pdk)`
layers them in that order: dict values merge recursively, lists and scalars in
an override replace what is under them. Any layer may be absent; a PDK with
neither override just gets the defaults.

For IO-cell floorplans, the PDN uses an additional `io_cell/<name>.json`
override within each PDK layer. The order is shipped common, shipped
`io_cell`, PDK-root common, then PDK-root `io_cell`. ICS55 uses this to
extend the core mesh through T4M2/RDL. PDK-root mesh overrides and
explicit project/workspace parameters still take precedence; other PDKs do
not inherit these layers. Switching back to IO-pin mode restores the core
defaults without replacing an explicitly configured or imported custom mesh.

Corner names, routing layers, cell lists and VT suffixes are all PDK-specific
and belong in an override, never in `defaults/`.

ICS55 routes signals from `MET2` up. `MET1` carries the
standard-cell pins, the cells' own internal metal and the row power rails, so
a bottom routing layer of `MET1` shorts signal wires into the rails and into
cell interiors; DreamPlace's global router also refuses the first metal layer
outright and reports every net that needs it as unrouted. Keep
`RT.-bottom_routing_layer`, `LayerSettings.routing_layer_1st` and
`gpugr_bottom_routing_layer` above the rail layer named by
`floorplan_ecc.json`.

Keep the ICS55 library paths and cell names in `PDK_ICS55()` in
`chipcompiler/data/pdk/builtins.py`. Put tool-specific defaults in the
tool's `configs/pdk/ics55-v2/` directory. Copying them into parameter defaults
would take precedence over the PDK's own `ecc-configs/` overrides.

## Bringing your own PDK

A PDK ECC has no built-in entry for needs no registration: set `[pdk] name` to
any string and `[pdk] root` to its tree. `get_pdk()` returns an empty `PDK`
whose `config_variant` is `""`, so every tool starts from the PDK-neutral
`defaults/` and inherits nothing from ICS55. Fill it in from two places:

- `[pdk.overrides]` in `ecc.toml` for the `PDK` fields below — which LEFs and
  Liberty files to read, buffer and tap cell names, `dont_use`, latch masters;
- `<pdk root>/ecc-configs/<tool>/<name>.json` for point-tool settings, so the
  PDK carries them instead of every project repeating them. Corner names are
  arbitrary strings, so a PDK with `SLOW`/`FAST` corners writes exactly that
  into `ecc-configs/ecc/sta_ecc.json`.

The defaults configure no corners at all, so nothing of ICS55's is assumed
silently: generated timing constraints need a `TYP`/`TYPICAL` scenario and
raise an error naming `config_overrides.sta.signoff` when none exists.
Per-project one-offs still belong in `config_overrides`.

## RC extraction inputs

`rcx_ecc.json` supplies native iRCX with a required `mapping_file` and a nonempty
`corners` list. Each corner declares its `name`, `temperature` values,
`process_file` (ITF), and `captab_file`. Relative process, capacitance-table and
mapping paths are resolved against the PDK root; absolute paths are preserved.

The ICS55 v2 profile reads all RCX inputs directly from the PDK (commit
`51106f06fafd2c70294dc2d6a26a5bb9c410ec38` or later):
`techfile/itf/ICsprout55_lefdef.map`, `techfile/itf/ICsprout55_<corner>.itf`,
and `techfile/signoff/ICsprout55_<corner>.captab`.
The separate `techfile/icsprout55.layermap` maps numeric layers for GDS stream-out.
Custom PDKs supply the same schema through `ecc-configs/ecc/rcx_ecc.json`.
Clock-tree capture reuses these inputs with a separate output directory.

ECC passes the complete configuration through `init_rcx(config)`, `run_rcx()`
and `destroy_rcx()`. Native iRCX reads each corner's **paired** process and
capacitance files; it does not reuse a typical table for other RC corners.
For example, the v2 Cbest entry is:

```json
{
  "name": "Cbest",
  "temperature": [-40, 125],
  "process_file": "techfile/itf/ICsprout55_Cbest.itf",
  "captab_file": "techfile/signoff/ICsprout55_Cbest.captab"
}
```

iRCX requires binary `IRCX_CAPTAB` signoff capacitance libraries (raw or
gzip-compressed) under `techfile/signoff/`, generated from each corner's `.itf`
process file via `captab_gen -mode signoff`. Legacy text signoff tables are
unsupported. The corresponding `.itf` supplies process geometry and resistance,
bound to LEF/DEF design layer names through `mapping_file`. All configured
RC/temperature pairs are extracted in one native lifecycle, each with its own
SPEF. ECC does not set `IRCX_MULTI_*` environment variables or split the run in
Python. Custom PDK profiles must also provide binary signoff tables matching
their corner `.itf` files.

On load, iRCX validates the binary header, CRC32 checksum, complete tensor
inventory, and canonical process-stack fingerprint (dielectric stack, routing
layer geometry, capacitive etch, and geometry scale) against the paired `.itf`;
mismatched or legacy tables fail extraction explicitly. Native etch-geometry
errors remain errors; switching tables does not bypass them.

## Cell-name overrides

`ecc.toml`'s `[pdk.overrides]` table can override any `PDK` dataclass field
(`dont_use`, `tech`, `lefs`, `libs`, `buffers`, `tap_cell`, ...) except
`name`, `version`, and `root`. Relative paths resolve against the project
directory (for paths explicitly configured outside the PDK, like a custom
`sdc`) or the PDK root (for PDK-content paths like `lefs`/`libs`).

For ICS55, validation normally checks the profile’s GDS libraries as well as
the technology LEF, cell LEFs and Liberty files. When a project overrides
all three of `tech`, `lefs` and `libs` and omits `gds`, preflight skips
the inherited GDS check. Supplying `gds` explicitly enables validation of
that list. A manual view set that passes preflight still needs the matching
GDS libraries for a complete stream-out.

### Check macro layouts before stream-out

`ecc pdk verify` compares the exact names of LEF `CLASS BLOCK` masters
with cells in the GDS libraries used for merging. A file name alone cannot
establish coverage. `ecc check` and run preflight perform this check for
flows that include `filler` or `harden`. A missing layout produces a
`missing_macro_gds` warning with the affected `masters`. An unreadable
library produces `macro_gds_unverified`. Warnings are advisory because
a LEF may also describe unused macros. Existing file validation still applies.

For any listed block used by the design, either keep its verified sibling
`<name>.gds` next to the macro LEF (for example `<core>_harden.gds` beside
`<core>_harden.lef`, containing a matching top cell) or include its physical
layout explicitly in `pdk.gds` (explicit `pdk.gds` definitions take precedence
over sibling discovery). Preserve the standard-cell and IO libraries when
setting the full list. Repeat `ecc pdk verify --json` and review the merge
report after hardening.
