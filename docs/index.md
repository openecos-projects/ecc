# ChipCompiler Documentation

Welcome to the ChipCompiler documentation center.

## CLI Guides

The `ecc` command-line tool includes offline guides in English and Chinese.

- **[CLI Tutorial](guides/ecc-tutorial.en.md)** / **[中文教程](guides/ecc-tutorial.cn.md)** - From zero to RTL → harden with a signoff package
  - Installing the ecc CLI, PDK, and Yosys
  - First project, the 22-step `rtl2gds` flow (plus the synthesis check inserted as `lec@synthesis`), signoff package, and reports
  - Tuning parameters, workspaces, and rerun scenarios
- **[CLI User Guide](guides/ecc-user-guide.en.md)** / **[中文用户指南](guides/ecc-user-guide.cn.md)** - All currently supported commands
  - Project and workspace management, execution, reports, viewers, experiments and diagnostics
  - Run selectors (`--resume`/`--from`/`--to`/`--only`), error-code reference, end-to-end workflows
- **[CLI Config Reference](guides/ecc-config-ref.en.md)** / **[中文配置参考](guides/ecc-config-ref.cn.md)** - `ecc.toml`, workspace files, and the parameter system
- **[Staged Floorplan Flow](guides/floorplan-flow.en.md)** / **[分阶段 Floorplan 流程](guides/floorplan-flow.cn.md)** - Pre-floorplan, macro placement, post-floorplan, and the macro-location Tcl handoff
- **[ECC Parameter Lifecycle](guides/ecc-parameter-lifecycle.en.md)** / **[ECC 参数生命周期](guides/ecc-parameter-lifecycle.cn.md)** - Maintainer/integration contract for parameter precedence, effective timing, CLI/GUI differences, and schema versioning
  - Priority matrix (`--set` > `ecc.toml [params]` > explicit `[design] frequency_mhz` > manifest frequency > schema defaults)
  - Fresh vs existing runs, `skip_steps` convergence
  - Drift and overwrite guards (`workspace_spec_drift`, `derived_configs_modified`)
  - `schema_version` registry for `home/` files

- **[Step Metrics Reference](guides/ecc-step-metrics.en.md)** / **[逐步骤指标参考](guides/ecc-step-metrics.cn.md)** — metric IDs, units and evidence by step
- **[Project tuning](guides/project-tuning.en.md)** / **[项目调优](guides/project-tuning.md)** — measured PPA, per-step resource history and a preview of the next experiment
- **[QoR reference](guides/ecc-qor-ref.en.md)** / **[QoR 参考](guides/ecc-qor-ref.cn.md)** — scoring, feasibility gates and evidence
- **[Sweep reference](guides/ecc-sweep-ref.en.md)** / **[Sweep 参考](guides/ecc-sweep-ref.cn.md)** — experiment plans, ranking and promotion
- **[PPA exploration guide](guides/ecc-ppa-dse-guide.en.md)** / **[PPA 探索指南](guides/ecc-ppa-dse-guide.cn.md)** — comparing and revalidating candidates

## Core Documentation

- **[PDK Selection and Configuration](pdk.md)** - `ECC_PDK_ROOT`, the ICS55 v2
  (9T) layout and point-tool `configs/defaults` + `configs/pdk/<variant>` overrides

- **[Development Guide](development.md)** / **[中文开发指南](development.cn.md)** - Development environment setup and workflows
  - Environment configuration
  - Code quality tools
  - Adding new EDA tools
  - Debugging and testing
  - Extending the `ecc` CLI

- **[Release Guide](release.md)** - Release branch and hotfix release workflow
  - Preparing `release/v*` branches
  - Version bump and CI validation
  - Publishing releases from `v*` tags

## Technical Specifications

### File Format Specifications

ChipCompiler supports various EDA file formats. Technical specifications for parser implementations:

- **[Filelist Grammar](specification/filelist-grammar.md)** - EBNF grammar for EDA tool filelists
  - Supports file paths, +incdir directives, comments, quoted paths
  - Parser implementation: `chipcompiler/utility/filelist.py`

### CLI Specifications

- **[CLI Design](specification/cli-design.md)** - Progressive-disclosure CLI design and roadmap
  - Grep-friendly summary lines with disclosure commands
  - Project, run, step, metric, artifact, issue, and config object model
  - Phased roadmap for project setup, debug, traceability, and exploration

## Quick Navigation

### I want to...

- **Get started with ChipCompiler** → See main [README](../README.md)
- **Run my first RTL-to-GDS flow** → [CLI Tutorial](guides/ecc-tutorial.en.md) / [中文教程](guides/ecc-tutorial.cn.md)
- **Look up an `ecc` command or option** → [CLI User Guide](guides/ecc-user-guide.en.md) / [中文用户指南](guides/ecc-user-guide.cn.md)
- **Understand `ecc.toml` / workspace files / parameters** → [CLI Config Reference](guides/ecc-config-ref.en.md) / [中文配置参考](guides/ecc-config-ref.cn.md)
- **Plan the next PPA experiment** → [Project tuning](guides/project-tuning.en.md) / [项目调优](guides/project-tuning.md) (`ecc doc tuning`)
- **Extend the CLI with new commands** → [CLI Dev Guide](development.md#extending-the-cli)
- **Manage GUI/background runs** → [CLI User Guide](guides/ecc-user-guide.en.md)
- **Set up development environment** → [Development Guide](development.md)
- **Create a release** → [Release Guide](release.md)
- **Add new tools** → [Development Guide - Adding EDA Tools](development.md#add-a-new-eda-tool)
- **Debug workflows** → [Development Guide - Debugging](development.md#debugging)

## Additional Resources

- [Main README](../README.md)
