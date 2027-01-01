# ECC Flow 工具配置参考（按步骤）

下文路径中的 `NN` 表示步骤序号。请从工作区 `home/flow.json` 的对应 `steps[].directory` 读取实际目录名。

本文整理 ECC RTL-to-Harden 流程中**每一步实际使用的工具配置文件、全部参数及其含义**。ICS55 示例采用主线 v2（9T）PDK。工具默认值和工艺覆盖见 [chipcompiler/tools/*/configs/](https://github.com/openecos-projects/ecc/tree/main/chipcompiler/tools/ecc/configs/)。

- 想了解命令用法 → [ECC CLI 用户指南](ecc-user-guide.cn.md)（终端：`ecc doc ug --lang cn`）；从零上手 → [入门教程](ecc-tutorial.cn.md)（终端：`ecc doc tutorial --lang cn`）
- 配置查看命令：`ecc config <step>`（列出该步骤实际生效的配置文件）；参数查看与修改命令：`ecc param`（见 §1.4）

## 0. 配置体系总览

STA 并行调度参数 `sta.max_parallel_corners` 为正整数，默认 5。设为 `1` 时串行运行。
实际并行数不超过生成的 STA JSON 中 `signoff` 的工艺/RC corner 组合数
（`ics55-v2` 默认 13 个组合）。
参数目录中的范围为 `[1, null]`，`null` 表示没有固定数值上限。

通过 `ecc param set sta.max_parallel_corners 3 --workspace baseline` 设置。
参数经标准配置刷新写入 STA JSON 的 `max_parallel_corners`。ECC/Studio Linux
runtime 还会根据可用 CPU 和内存余量限制并行度。非 Linux 平台串行运行。
`ECOS_AGENT_STA_WORKERS` 不再覆盖此配置。

### 0.1 配置文件放在哪

每次运行（run）的 workspace 下有一个共享 `config/` 目录，非 DreamPlace 步骤的 JSON 配置都落在这里，**同名文件会被后运行的步骤原地重写**（每步只更新与自己相关的字段）。DreamPlace 是例外：`config/dreamplace_ecc.json` 只是 workspace 的**基线**，每个 DreamPlace 步骤各自写入并读取自己的 `<step dir>/config/dreamplace_ecc.json`，任何 DreamPlace 步骤都不会共用或覆盖其他步骤的文件（见 §1.6）：

```
<workspace>/                 # 新项目/manifest 项目为 <project>/<id>；legacy 项目为 runs/<id>
├── home/
│   ├── params.toml        # schema_version 4；参数中枢（见 §1）
│   ├── flow.json          # schema_version 3；步骤状态
│   └── config-derived-manifest.json # 上次配置派生后的文件哈希
├── config/                # ← 本文档的主角：11 个 JSON + Tcl 交接文件
│   ├── db_ecc.json        # 数据库构建（读入 LEF/DEF/网表/LIB/SDC，每个 ecc 步骤共用）
│   ├── floorplan_ecc.json # 布局规划
│   ├── cts_ecc.json       # 时钟树综合
│   ├── routing_ecc.json     # 布线
│   ├── drc_ecc.json       # DRC（空配置，规则来自 tech LEF）
│   ├── filler_ecc.json    # 填充单元
│   ├── rcx_ecc.json       # 寄生提取
│   ├── sta_ecc.json       # 静态时序分析（多 corner）
│   ├── sizer_ecc.json     # ECC Sizer hold pass 选项
│   ├── dreamplace_ecc.json# DreamPlace 基线；每个 DreamPlace 步骤解析出自己的副本（见下）
│   ├── emir_ecc.json      # iEMIR 工艺文件选择
│   └── macro_location.tcl # 宏摆放 Tcl 交接文件（见 §1.5；由 macro_placement 或 macro.placements 参数写出）
├── NN_synthesis_yosys/
│   └── data/global_var.tcl  # 综合步骤的"配置"（Tcl 变量，非 JSON）
├── NN_lec@synthesis_kepler_formal/  # 插入的 RTL vs 网表 SEC 检查（data/lec_config.yaml、data/rtl.f）
├── NN_macro_placement_ecc/
│   └── data/macro/floorplan_ecc_macro.json  # iFP 运行时输入
├── NN_placement_dreamplace/
│   └── config/dreamplace_ecc.json  # 该步骤自己的 DreamPlace 配置（
│                                   # diff_opt、diff_sizing、legalization、timing_optimization 同理）
├── NN_timing_optimization_sizer/
│   └── script/<design>.{env_file,cmd_file}  # 自动生成的 Sizer 配置
└── NN_post_route_lec_kepler_formal/  # 布线后 LEC 步骤（默认引擎；YAML 配置）
```

> `cts.max_fanout` 设置 `cts_ecc.json` 中时钟树缓冲器的扇出上限。生成的 SDC 通过独立的 `set_max_fanout 32 [current_design]` 约束全设计的扇出。

### 0.2 配置值从哪来（生成机制）

配置文件在 workspace 创建时从模板复制，随后按三层来源刷新（实现：`init_workspace_config` / `refresh_workspace_config` / `update_step_config`）：

```mermaid
graph LR
    A["ecc.toml [params]<br/>/ ecc run --set"] -->|"规范参数 + 每步骤直配 schema"| B["home/params.toml<br/>(params + config_overrides)"]
    C["PDK 描述<br/>(data/pdk/)"] -->|"buffers / tap / endcap<br/>site / liberty corners"| B
    B -->|"参数→字段目标<br/>derive_parameter_configs"| D["config/*.json"]
    B -->|"该步骤的 step_params"| G["&lt;step dir&gt;/config/dreamplace_ecc.json"]
    D -->|"DreamPlace 基线"| G
    E["模板 tools/ecc/configs/*"] -->|复制缺失的缺省文件| D
    F["步骤调度（每步运行前）"] -->|"重写输入输出路径<br/>等 step 相关字段"| D
```

| 来源 | 决定的内容 | 举例 |
|---|---|---|
| 模板默认值 | 算法类参数的出厂值 | CTS `skew_bound=0.08` |
| 用户参数 | 旧语义参数 + 全部已审核静态工具字段 | `floorplan.core_util` → `die_util.utilization`；`cts.skew_bound` → cts JSON |
| PDK | 工艺相关单元与库 | `buffer_type` ← PDK buffers 列表；STA liberty corners |
| 步骤调度 | 输入/输出路径（链式传递） | `db_ecc.json` 的 `def_path` 每步指向上一步输出 |

> ⚠️ **不要直接手改 `config/` 下的受管文件**：JSON 参数字段会在步骤运行前按 `params.toml` + PDK 重新刷新，宏摆放则有独立的 `ecc macro` 接口。`home/config-derived-manifest.json` 记录每次派生后的受管 JSON 和 `macro_location.tcl`；`ecc workspace refresh` 会先与该记录比对，发现后续修改时返回 `derived_configs_modified`，而不会默默丢弃手改内容；只有确定要覆盖时才加 `--force`。旧 workspace 若还没有该清单，因无比对基线，首次 refresh 会直接进行。正确入口是 `ecc param set`、`ecc macro`、`ecc.toml [params.*]` 或一次性 `ecc run --set`。workspace 的输入、输出、临时和生成文件路径不会作为 CLI 参数暴露；PDK 内容路径使用 `pdk.*` 参数（见 §1.2）。

### 0.3 每个步骤用到哪些配置

`ecc config <step>` 的真实输出归纳。每个工具包在 `STEP_CONFIG_READS`（`chipcompiler/tools/<tool>/__init__.py`）中声明其步骤读取的 workspace 配置；只读取共享配置一部分的步骤精确到字段。参数失效从读取该参数所写字段的最早步骤开始重跑：

| 步骤 | db_ecc | 专属配置 | 说明 |
|---|---|---|---|
| synthesis | ✓（仅 `INPUT.lib_path`） | `global_var.tcl`（Tcl） | Yosys 用 Tcl 变量驱动，不走 JSON；从 `db_ecc.json` 读取额外 Liberty 文件 |
| lec@&lt;step&gt; | — | 引擎生成配置 | 插入的 LEC 检查（`[flow] insert_steps`）；`lec@synthesis` 比较 RTL 与综合后网表，其他插入检查比较该步骤网表与综合网表；kepler-formal（YAML）；未证明时步骤失败并终止后续流程，见 §11 |
| pre_floorplan | ✓ | `floorplan_ecc.json` | 初始 die 和 core 规划 |
| macro_placement | ✓ | `floorplan_ecc.json`（`macro_placer`）、`routing_ecc.json`（布线层上下限）、`macro_location.tcl` | ECC 默认运行 iFP，手摆时保留交接文件（见 §1.5） |
| post_floorplan | ✓ | `floorplan_ecc.json`、`routing_ecc.json`（布线层上下限）、`macro_location.tcl` | 读取 Tcl 宏摆放交接文件 |
| preplace | ✓ | `sizer_ecc.json` + `sta_ecc.json`（`liberty`）+ `routing_ecc.json`（层范围） | Sizer 读取 MIN corner Liberty、布线层范围和 hold 阶段设置 |
| placement | — | 步骤 `config/dreamplace_ecc.json` + `sta_ecc.json` | 由 workspace 基线加该步骤自己的值解析而来；时序驱动布局把 `sta_ecc.json` 交给原生时序引擎 |
| diff_sizing | — | 步骤 `config/dreamplace_ecc.json` + `sta_ecc.json` | 独立可微 sizing，使用自己的 DreamPlace 取值 |
| cts | ✓ | `cts_ecc.json` | |
| legalization | — | 步骤 `config/dreamplace_ecc.json` | 基线加 `legalization.*` 取值，再加合法化强制项 |
| timing optimization | ✓ | `sizer_ecc.json` + `sta_ecc.json`（`liberty`）+ `routing_ecc.json`（层范围）+ 步骤 `config/dreamplace_ecc.json` | Sizer 使用 ECC 配置和生成的脚本，随后用自己的步骤配置做内部 DreamPlace 合法化；见 §6 |
| routing | ✓ | `routing_ecc.json` | |
| filler | ✓ | `filler_ecc.json` | |
| lvs | — | 无 | 工具默认行为 |
| drc | ✓ | `drc_ecc.json`（空） | 规则来自 tech LEF |
| antenna_check | ✓ | 无 | 读取 `db_ecc.json`；advisory 步骤，分析未完成不会单独中断 flow |
| post_route_lec | — | 引擎生成配置 | 对 `filler` 网表做布线后 LEC（kepler-formal），见 §11 |
| rcx | ✓ | `rcx_ecc.json` | corner 由 PDK 决定（见 §12） |
| sta | ✓ | `sta_ecc.json` + `rcx_ecc.json` | 读 rcx 配置以对齐 SPEF |
| power_analysis | — | 无显式步骤配置 | 运行器内部复用 `db_ecc.json`，未在 `STEP_CONFIG_READS` 中声明 |
| emir | ✓ | `emir_ecc.json` | iEMIR 工艺文件；advisory 步骤，见 §13.5 |
| harden | — | 无专属配置 | 工具内部复用 `db_ecc.json` 定位输入输出，但未在 `STEP_CONFIG_READS` 中声明；`ecc config harden` 会明确显示该步骤没有配置 |

### 0.4 Workspace 分析调度

执行模式归属于单个 workspace，保存在 `home/flow.json` 的
`options.execution.step_subprocess`，不写入项目的 `ecc.toml` 或 `home/params.toml`。

```bash
# 查看保存值、实际生效值及覆盖来源。
ecc workspace execution baseline --project /path/to/project
# 串行运行独立的检查步骤。
ecc workspace execution baseline --project /path/to/project --no-step-subprocess
# 允许无依赖关系的检查步骤并行运行。
ecc workspace execution baseline --project /path/to/project --step-subprocess
# 创建时指定；derive 和 refresh 也支持这两个选项。
ecc workspace create experiment --project /path/to/project --no-step-subprocess
```

修改执行模式保留已完成的步骤和结果。写入时使用 workspace 锁；`--no-wait`
在 workspace 忙时直接返回错误。`--expected-revision` 和 `--command-id`
分别支持版本检查和幂等重试。派生或刷新 workspace 时，未指定执行模式就保留原值。
旧 workspace 缺少此字段时默认允许并行检查。每个步骤仍在独立 worker 中运行。并行检查仍遵循依赖关系和内存
限制；两种模式下，具体 EDA 工具都可能使用自己的线程。

显式设置的 `ECC_STEP_SUBPROCESS` 临时覆盖保存值（`0` 串行检查，其他值允许并行检查），不会回写配置。

## 1. 参数传递链（用户可调参数）

### 1.1 旧语义参数（12 个）

来源：[chipcompiler/data/parameter_schema.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/data/parameter_schema.py) 的 `_LEGACY_PARAM_REGISTRY`（`PARAM_REGISTRY` 的兼容段；直配参数见 §1.2 的 `config_params/` schema）；`chipcompiler/cli/project/params.py` 现在仅是 CLI 兼容 facade。这些参数保持兼容；优先级：`--set` > `ecc.toml [params]` > 默认值。「写入位置」列为该参数最终落到的工具配置字段。

| 参数 | 类型 / 范围 | 默认 | 写入位置（config 字段） | 含义 |
|---|---|---|---|---|
| `design.frequency_mhz` | float [1e-6, 10000] MHz | 100.0 | 综合脚本 `clk_freq_mhz` + 自动 SDC 时钟周期 | 目标时钟频率 |
| `floorplan.core_util` | float [0.01, 1.0] | 0.4 | floorplan `die_builder.die_util.utilization` | 核心利用率（面积按单元面积/利用率反推） |
| `floorplan.core_margin` | float×2（µm） | [2, 2]（sg13g2：[17.5, 17.5]） | floorplan `die_builder.margin.{left,right,top,bottom}_micron` | 核心到 die 边的留白 [水平, 垂直] |
| `floorplan.aspect_ratio` | float [0.1, 10] | 1.0 | floorplan `die_builder.die_util.aspect_ratio` | 核心宽高比 |
| `cts.max_fanout` | int [1, 200] | 32 | `cts_ecc.json` → `max_fanout` | 时钟缓冲器最大扇出 |
| `place.target_density` | float [0.1, 1.0] | 0.4 | dreamplace `target_density` | 全局布局目标密度 |
| `place.stop_overflow` | float [0.0, 1.0] | 0.1 | dreamplace `stop_overflow` | 全局布局溢出收敛目标 |
| `place.cell_padding_sites` | int [0, 64]（site 数） | 1 | dreamplace `cell_padding_sites` | 单元 X 方向 padding（绕线拥塞缓解） |
| `place.routability_opt_flag` | {0, 1} | 1 | dreamplace `routability_opt_flag` | 布局阶段开启绕线拥塞驱动优化 |
| `route.bottom_layer` | MET1–MET5 | MET2 | route `RT.-bottom_routing_layer` + db `LayerSettings.routing_layer_1st` | 绕线最低层 |
| `route.top_layer` | MET2–MET6 | MET5 | route `RT.-top_routing_layer` | 绕线最高层 |
| `sta.max_paths` | int [1, 100000] | 1000 | STA 引擎参数（不落 JSON，运行时传入） | 每份 STA 时序报告的最大路径数 |

`place.*` 各行为按步骤的 DreamPlace 参数（§1.6）：设置时需带步骤，如 `placement:place.target_density`。

### 1.2 每步骤直配 schema 与 PDK 路径

`chipcompiler/data/config_params/` 为每个配置 owner 保留一个人工审核的 Python schema 文件。所有静态工具字段均可由 `ecc param` 修改；默认 `ecc param list` 只保留旧参数和已覆盖字段，使用以下命令检查完整字段、类型和 JSON 目标：

```bash
ecc param list --step cts
ecc param list --step pre_floorplan
ecc param list --all              # 完整审核 schema
ecc param list --all --plain      # 完整目录，含 pdk.* 路径参数
ecc param set cts.skew_bound 0.05
ecc param set floorplan.phy_placer.well_tap.distance_micron 30.0
ecc param set cts.routing_layer '[4, 5]'
ecc run --set placement:place.num_threads=12
```

标量按 schema 类型解析；列表和对象值使用 JSON 字面量，数组整体替换。持久化值写入嵌套 TOML 表，例如：

```toml
[params.floorplan.phy_placer.well_tap]
distance_micron = 30.0

[pdk.overrides]
tech = "prtech/techLEF/N551P6M_ecos.lef"
```

`die_builder` 的 `die_util`/`margin` 等旧字段不在此列，仍通过 §1.1 的语义参数（`floorplan.core_util`、`floorplan.core_margin`、`floorplan.aspect_ratio`）设置。

允许的 PDK 路径参数为 `pdk.tech`、`pdk.lefs`、`pdk.libs`、`pdk.gds`、`pdk.mapping_file`、`pdk.sdc` 和 `pdk.spef`；其中 `tech/lefs/libs/gds/mapping_file` 是 PDK 内容路径，相对 `pdk.root` 解析，而 `pdk.sdc`/`pdk.spef` 是设计数据，相对**项目目录**解析；显式提供的路径都做文件存在校验。`pdk.root` 仍使用 `ecc pdk set-root`。workspace 内置路径（DB 的 DEF/网表/输出、DreamPlace 的输入/结果目录、步骤临时目录和 STA 多 corner liberty 结构）均不提供 CLI 参数。

### 1.3 参数中枢 params.toml

`home/params.toml` 是带 schema 版本的文档。当前文件在顶层写入 `schema_version = 4`。旧版本（包括无版本文件和 `home/parameters.json`）会被拒绝，并提示创建新 workspace。如文件声明的版本高于当前 ECC 支持上限，则返回 `unsupported_schema_version`，不会静默解析。

该文件保存规范化的 workspace 参数、`config_overrides` 以及 **flow 运行后回填的结果值**（如实际 die/core 尺寸、利用率）。`config_overrides` 是 CLI 从审核 schema 生成的嵌套 TOML 补丁；每次 workspace 刷新都会在 PDK 和语义参数映射之后重新应用。

文件由四个节区构成：

| 节区 | 内容 |
|---|---|
| `[design]` | `name` / `top` / `clock_port` / `frequency_mhz`，与项目级 `ecc.toml [design]` 同词汇 |
| `[pdk]` | `name` / `root` / `config`；`config` 以 workspace 相对路径存储，加载时还原为绝对路径 |
| `[flow]` | `preset = "rtl2gds"`，或 `start` + `end` 成对出现（只接受持久化规范步骤名），另可声明 `skip_steps`、`lec_engine` 与 `insert_steps`；目标缺省时由 `home/flow.json` 的首末步骤推导 |
| `[params]` | 规范扁平参数（snake_case）；嵌套值渲染为子表（如 `[params.die]`、`[params.floorplan.phy_placer.well_tap]`）；`[params.step_params.<step>]` 保存按步骤的 DreamPlace 取值（§1.6） |

**身份参数在运行时仍使用规范扁平键，但 v4 不在文件中保存两份**：`design`、`top_module`、`clock`、`frequency_max`、`pdk`、`pdk_root`、`pdk_config` 以 `[design]`/`[pdk]` 的人读词汇持久化；加载时重建为程序消费的 `[params]` 扁平键。这样 `[design]`/`[pdk]`/`[flow]` 保持与 `ecc.toml` 同词汇，步骤参数、`config_overrides` 与回填结果仍由运行时扁平参数中枢提供。

保存时身份字段只渲染到 `[design]`/`[pdk]`。写入采用临时文件 + 原子 rename，不穿透 symlink。

通过 `ecc param set KEY VALUE --workspace NAME` 写入的已创建 workspace 覆盖也保存在 `[params]`：实际参数值与 `config_overrides` 共同决定刷新后的步骤配置，`workspace_param_overrides` 列表记录 `key`、首次修改前的 `baseline` 和当前 `value`，供 `ecc param diff --workspace NAME` 使用。`ecc param unset KEY --workspace NAME` 会恢复该 `baseline` 并清除这条本地覆盖记录；其所属步骤及后续步骤会失效，直到再次运行。PDK 资源路径和引用不能在此处局部修改，应更新 `ecc.toml` 后执行 `ecc workspace refresh NAME`。

### 1.4 参数配置 CLI 命令（`ecc param`）

参数的查看与修改统一走 `ecc param` 子命令（子命令定义：[chipcompiler/cli/commands/param.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/commands/param.py)；项目作用域实现：[chipcompiler/cli/command_handlers/param.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/command_handlers/param.py)，workspace 作用域实现：[chipcompiler/cli/command_handlers/workspace_params.py](https://github.com/openecos-projects/ecc/blob/main/chipcompiler/cli/command_handlers/workspace_params.py)）：

| 命令 | 作用 |
|---|---|
| `ecc param list [--step STEP] [--all]` | 列出参数。缺省只显示 §1.1 的旧语义参数和已显式覆盖的直配参数；`--step STEP` 按 group/applies 过滤出该步骤的完整已审核 schema；`--all` 显示全部审核 schema（配置了 flow preset 时，`pdk.*` 参数仅出现在 `--all --plain`） |
| `ecc param show KEY` | 单参数详情：当前值 / 默认值 / 来源 / 类型 / 取值范围 / 写入目标（`maps_to`、`config_target`、`pdk_target`）及描述 |
| `ecc param set KEY VALUE` | 校验后写入参数覆盖（两种作用域见下表）；取值非法（超范围、不在 choices、类型不符）直接报 `invalid_value`，不落盘 |
| `ecc param unset KEY` | 移除该参数的覆盖，恢复默认值（workspace 作用域恢复到首次修改前的 `baseline`） |
| `ecc param apply [--set KEY=VALUE...] [--unset KEY...]` | 原子批量应用多个 set/unset 修改（默认项目作用域；`--workspace NAME` 指定单个 workspace，workspace 作用域下 `--step STEP` 把批次限制为该步骤可配置的参数）。批内任一校验失败则什么都不写 |
| `ecc param diff` | 只列出与默认值不同的参数（workspace 作用域：局部覆盖及其 `baseline`） |

所有子命令共享的通用选项：

| 选项 | 作用 |
|---|---|
| `--project DIR` | 指定项目目录（缺省为当前目录） |
| `--workspace NAME` | 切换到 workspace 作用域：操作 project.json 清单中声明的指定 workspace，而不是项目 `ecc.toml` |
| `--plain` | 机器可读的 `key=value` 输出（便于脚本解析）；缺省为人类可读文本 |
| `--json` | 记录数组输出——仅 `list`、`show`、`diff` 支持 |

两种作用域的行为差异：

| | 项目作用域（默认） | workspace 作用域（`--workspace NAME`） |
|---|---|---|
| 写入位置 | `ecc.toml` 的 `[params.<group>]` 或 `[pdk.overrides]`（保留注释与格式） | `<workspace>/home/params.toml` 的 `[params]`，同时记录 `workspace_param_overrides` |
| 生效时机 | 下次 `ecc run` **新建** workspace 时 | 立即刷新生成配置；参数所属步骤及其后缀标记为待执行（输出 `from_step` / `invalidated_steps`），后续 `ecc run --workspace NAME` 从该步骤续跑 |
| 可改参数 | 全部已审核 schema（含 `pdk.*` 路径参数） | 不含 `pdk.*`（路径改动必须改 `ecc.toml` 后执行 `ecc workspace refresh NAME`）；且按步骤取值所属的步骤必须存在于该 workspace 的持久化 flow，否则报 `unknown_flow_step`（workspace 级参数的所有相关步骤都不在 flow 中时报 `parameter_not_in_flow`） |
| 前提 | 项目须有 `ecc.toml`；缺少该文件的纯清单项目会报 `param_requires_ecc_toml` | 须为清单项目中声明的受管 workspace（否则报 `workspace_param_requires_managed_workspace`） |
| 恢复 | `unset` 从 `ecc.toml` 删除对应键 | `unset` 恢复 `baseline` 并清除该条覆盖记录 |

取值解析：标量按 schema 类型解析；列表与对象必须写成 JSON 字面量，数组整体替换，例如 `ecc param set cts.routing_layer '[4, 5]'`。

一次性覆盖用 `ecc run --set KEY=VALUE`：仅在**新建**（含 `--overwrite`）workspace 时生效并记录到 `home/cli-param-overrides.json`；对已有 workspace 使用会报 `set_requires_fresh_run`，此时应改用 `ecc param set KEY VALUE --workspace NAME` 或 `--overwrite` 重建。

完整命令输出示例见 [ECC CLI 用户指南 §9](ecc-user-guide.cn.md)（终端：`ecc doc ug --lang cn`）。

#### 自动几何快照

`geometry.mode` 控制 ECC 何时为物理步骤生成 Chip Viewer 几何快照：

| 模式 | 行为 |
|---|---|
| `eager`（默认） | 在步骤执行期间生成快照。 |
| `lazy` | 保留重建快照所需的 DEF 和可视化数据。用 `ecc chipview` 打开该步骤时按需生成快照或复用缓存。 |
| `off` | 跳过自动快照和布局缩略图。Replay 和时钟树可视化暂停生效，但保留用户设置。 |

`replay.enabled` 默认为 `true`。即使选择 `lazy`，Replay 正在录制的步骤仍需立即生成快照。
如需推迟生成快照，可关闭 Replay，例如：

```bash
ecc run --workspace fast --set geometry.mode=lazy --set replay.enabled=false
ecc chipview --workspace fast --step cts --materialize-only
```

`ecc chipview --step <step> --materialize-only` 仅生成或校验缓存，不启动查看器。
`geometry.clock_tree` 默认为 `true`，在模式不是 `off` 时控制 `post_floorplan`、`cts` 和
`filler` 的时钟树可视化数据采集。

已有 workspace 可用 `ecc param set geometry.mode lazy --workspace default` 切换模式。
这些输出设置仅影响之后执行的步骤，不会让已完成的步骤失效，也不会删除已有快照。
DEF、网表、GDS、报告、分析和显式执行的 `ecc defview` 不受影响。

`geometry.snapshot` 是兼容旧配置的别名：写入 `true` 表示 `eager`，写入 `false` 表示 `off`；
读取时，`eager` 和 `lazy` 均返回 `true`。建议在同一配置层或同一批操作中只用一个键，
取值冲突会报错。对任一键执行 `unset` 都恢复同一基线。

### 1.6 按步骤的 DreamPlace 参数

主目标为 DreamPlace 配置的参数（`place.*`、`legalization.*`、diff_opt 与 diff_sizing 参数）**每个流程步骤各有一个取值**。placement、diff_opt、diff_sizing、legalization 以及 timing_optimization 的内部合法化，各自由 workspace 基线 `config/dreamplace_ecc.json` 加该步骤的取值解析出 `<step dir>/config/dreamplace_ecc.json`，步骤之间不会互相改写。参数只能设置在其 `applies` 声明的步骤上（见 `ecc param show KEY`）；legalization 只接受 `legalization.*` 参数；不带步骤设置按步骤参数会返回 `parameter_step_required`。

步骤写在键里，形如 `<step>:<param>`：

```bash
ecc param set placement:place.target_density 0.7                  # ecc.toml [params.step.placement.place]
ecc param set --workspace NAME diff_opt:place.timing_sizing_action up
ecc param apply --workspace NAME --step placement --set place.target_density=0.7
ecc run --set placement:place.num_threads=12
```

```toml
[params.step.placement.place]
target_density = 0.7
```

在 workspace 中，取值保存在 `params.toml` 的 `[params.step_params.<step>]` 下，journal 记录带有 `step`，修改只从该步骤开始失效。`route.bottom_layer`/`route.top_layer` 仍为 workspace 级（不带步骤的键）。workspace 级参数的修改会从读取其任一目标配置的最早 flow 步骤开始失效：`route.bottom_layer` 还会写入 floorplan 的 db 配置，因此从 pre_floorplan 开始失效；`macro_placement` 读取 `route.top_layer` 来设置 iFP 宏保护，因此完整流程从该步骤开始失效。

### 1.5 宏摆放引擎与手工摆放（`ecc macro`）

`macro_placement` 由 `ecc` 执行（插入 `lec@synthesis` 时目录为 `04_macro_placement_ecc/`）。默认的 `macro.engine = "ifp"` 使用原生 C++ iFP 在 CPU 上进行考虑设计规则（DRC）的解析式宏摆放，无需 GPU 或 DreamPlace。若要使用 DreamPlace，可在 `ecc.toml` 的 `[params]` 下设置 `macro.engine = "dreamplace"`。仅在使用该引擎自动摆放宏时才需要步骤目录中的 `config/dreamplace_ecc.json`。

`macro.placements` 是由 `{instance, x, y, orientation}` 对象组成的 JSON 数组，坐标单位为微米。可通过 `ecc macro`、Chip Viewer 或 `ecc.toml` 设置。创建或刷新工作区时，ECC 将其写入 `config/macro_location.tcl`。列表非空时跳过自动摆放，照常加载和保存设计。`post_floorplan` 按 Tcl 文件固定宏，使用配置的 halo 和阻挡设置。未强制手摆时，清空列表即可恢复所选自动引擎。

| 命令 | 作用 |
|---|---|
| `ecc macro set INSTANCE --x X --y Y --orient ORIENT` | 按 instance 新增/更新一条摆放（方向：`R0`、`R90`、`R180`、`R270`、`MX`、`MY`、`MX90`、`MY90`） |
| `ecc macro remove INSTANCE` | 删除一条摆放；删除最后一个条目会清空该参数 |
| `ecc macro import PATH` | 解析 `placeInstance` 交接文件（微米、R 记法；跳过注释与 `setInstancePlacementStatus` 行）并整表替换该参数；空文件清空参数，畸形语句整体报错不写入 |
| `ecc macro show` | 列出当前摆放与生成的 Tcl 路径；workspace scope 额外解析现有 Tcl 输出 `file_placements` 与 `diverged`（文件与参数是否一致） |

`ecc param` 的两种 scope 都适用：项目 scope（默认）把列表存进 `ecc.toml` `[params.macro]`，在下一次新建 run 或 `ecc workspace refresh` 时生效；`--workspace NAME` 写入 `home/params.toml`，立即重生成 Tcl，并把 `macro_placement` 及其后缀标记为待重跑。该列表也可以按普通 JSON 参数设置，例如 `ecc param set macro.placements '[{"instance": "u0", "x": 10.0, "y": 20.0, "orientation": "R0"}]'`。

设置 `macro.manual_placement true`（参数 ID 为 `macro.manual_placement`，在 Studio 中位于 Floorplan 配置下；例如 `ecc param set macro.manual_placement true --workspace default`）可把 `macro_placement` 变成强制手摆检查点。启用后，只有当 `macro.placements` 非空且生成的 `config/macro_location.tcl` 包含可解析的摆放时该步骤才继续；否则步骤以未完成状态中断。请先在 Chip Viewer 完成并保存宏摆放，或执行 `ecc macro` 命令，再重跑该步骤。该检查对没有硬宏的设计同样生效，因此仅在确实需要手摆宏时启用。

交接文件必须覆盖设计中的全部硬宏，否则 `post_floorplan` 会报出缺失的实例名。文件格式详见 [floorplan-flow.cn.md](floorplan-flow.cn.md)。

### 1.6 自动生成的 SDC

创建 workspace 时，ECC 读取 `[design].sdc` 指定的五组输入文件，在 `origin/pre_CTS/` 和 `origin/post_CTS/` 生成各 corner 的约束。默认入口为 pre-CTS 的 TYP/TYPICAL Tcl；CTS 及之前的步骤读取 pre-CTS，之后读取 post-CTS，最终 STA 按配置的各 corner 读取。不再接受完整 SDC/Tcl 直通输入，须先将其中的设计约束转换为下述五组。生成脚本的首行标记为 `# ECC-generated SDC file`。

生成的 Tcl 包含输入文件的 `primary_clocks` 命令，以及对应 corner 的 IO 约束、OCV derate、setup/hold uncertainty、transition 和 fanout 约束。读入设计后，Python 根据实际 iDB 中是否存在 IO cell，直接生成对应的 IO 约束，不再通过配套的 `timing_io.tcl` 或 Tcl 条件分支选择。尚未读入设计时，初始文件包含明确的未准备错误；时序工具执行前会用完整约束替换。同一 corner 的 pre-CTS 与 post-CTS 规则一致，只有 post-CTS 增加 `set_propagated_clock [all_clocks]`（无时钟设计除外，见 1.8）。

### 1.7 用户填写的五组时序输入

`ecc init gcd` 会在项目根目录生成 `timing_constraints_template.tcl`，含默认生效的 `clk`/100 MHz 时钟，以及另外四组的注释示例。`ecc.toml` 和 `project.json` 都指向这个文件。虽然后缀是 `.tcl`，输入内容是 **五个 TOML 字符串**，不能直接 `source`；ECC 生成的 pre/post-CTS 文件才是可执行 Tcl。

直接修改 `timing_constraints_template.tcl`，或通过 CLI 指定其他五组输入文件：

```bash
ecc project set design.sdc /path/to/gcd.tcl --project /path/to/project
```

文件根部必须保留五个键，不加 `[params.sdc]` 表头。把内容写入三单引号之间，不用的可选部分留空。三单引号保留 Tcl 的反斜杠、换行及 `$变量`，示例中的对象名和数值须按设计修改。

```toml
# 1. 主时钟：周期单位 ns；10 ns = 100 MHz，所有 corner 共用。
# 每行一条 create_clock；第一条也提供流程的主时钟参数。
primary_clocks = '''
create_clock -name CLK_clk -period 10 [get_ports clk]
# create_clock -name CLK_clk_aux -period 40 [get_ports clk_aux]
'''

# 2. 派生时钟：取消下面示例的注释前，先确认源和目标引脚存在。
generated_clocks = '''
# create_generated_clock -name CLK_div2 -divide_by 2 \
#     -source [get_ports clk] [get_pins u_div/clk_reg/Q]
'''

# 3. 时钟分组：只对真正异步的时钟域设置，并包含各自派生时钟。
# 无 IO cell 时，还应把 V<时钟名> 放入对应组。
clock_groups = '''
# set_clock_groups -asynchronous \
#     -group {CLK_clk VCLK_clk} -group {CLK_clk_aux VCLK_clk_aux}
'''

# 4. 用户 IO 约束：在自动 IO 约束之后执行。下面的 ns 数值仅为示例。
io_constraints = '''
# set_input_delay 0.1 -max -clock CLK_clk [get_ports data_in*]
# set_output_delay 0.0625 -max -clock CLK_clk [get_ports data_out*]
'''

# 5. 时序例外：需有设计依据，不要机械地把所有复位路径设为 false path。
timing_exceptions = '''
# set_false_path -from [get_ports reset_n]
# set_multicycle_path -setup 3 -end -to [get_ports data_out*]
# set_multicycle_path -hold 2 -end -to [get_ports data_out*]
'''
```

- 生成位置仍为 `origin/pre_CTS/<corner>_<temperature>_<RC>.tcl` 与 `origin/post_CTS/...`。各 corner 使用相同的主时钟命令及周期，corner 对应的 golden 规则仍保留；只有 post-CTS 额外开启传播时钟。
- 主时钟使用 `create_clock -name NAME -period NS [get_ports PORT]`；内部引脚改用 `get_pins PIN`。支持小数周期、引号/花括号名称、反斜杠续行、查询的 `-quiet`，以及可选的 `-waveform {上升沿 下降沿}`。每个逻辑行一条命令、一个确定的端口/引脚，时钟名不可重复。主时钟部分不接受变量、表达式、通配符、无源虚拟时钟、`-add` 或 Tcl 控制流；不支持的输入会明确报错。
- 保留用户指定的时钟名及端口/引脚类型。无 IO cell 时，只为端口时钟创建 `V<时钟名>` 虚拟接口时钟，并保持周期和波形一致；主时钟名应避免与其重名。例如 `CLK_clk` 对应 `VCLK_clk`。
- 执行顺序：主时钟 → 无 IO cell 时的端口虚拟时钟 → 派生时钟 → 分组 → 自动 IO 约束 → 用户 IO 约束 → 时序例外 → golden 电气/时序约束 → post-CTS 传播时钟。五段命令保留原文，后四段还可使用 `$corner`、`$rc_para`；是否覆盖或叠加已有 IO 延迟取决于命令选项。
- 填写 `primary_clocks`，不再填写 `design.clock_port` / `frequency_mhz`。第一条命令的对象和 `1000 / 周期(ns)` MHz 用作流程所需的单主时钟参数。留空或仅注释会在新运行开始前报错。这不代表每个原生工具都已支持多时钟优化。
- 每个 `get_ports` 对象（以及旧式 `clock_list` 中不含 `/` 的对象）必须是顶层模块的端口：综合会用其网表（后续所有步骤读取的就是它）逐一核对，不存在时综合失败，报 `clock target '<name>' of the timing constraints is not a port of top module '<top>'` 并给出最接近的端口名。`get_pins` 对象和用户提供的完整 SDC 不做此检查。
- 对这类 workspace，`ecc param set design.frequency_mhz VALUE --workspace NAME` 和批量调参会拒绝与第一条主时钟不同的频率。要调频，请修改项目时序输入文件中的 `-period` 并创建新 workspace；旧 `clock_list` 格式的 workspace 仍支持频率覆盖。
- 主时钟和派生时钟的周期都由 ECC 计算，因为各时序引擎没有共同的命令可以查询派生时钟周期。因此 `generated_clocks` 每个逻辑行只接受一条字面量 `create_generated_clock -name NAME -source SOURCE ... TARGET`，并从 `-divide_by`、`-multiply_by`、`-edges`、`-combinational` 中选用一个；Tcl 变量、表达式和其他命令会被拒绝。主时钟依次取 `-master_clock`、`-source` 上唯一的时钟、整个设计唯一的时钟；三者都不适用时（例如 `-source` 上有多个时钟），请用 `-master_clock` 指明。在同一对象上再定义时钟须加 `-add` 和 `-master_clock`。`-source` 和 `TARGET` 可用 `get_ports`、`get_pins` 或直接写名称，不支持通配符；同名的端口和引脚是不同对象，因此若两者上都有时钟，直接写名称会被拒绝，除非用 `-master_clock` 指明主时钟。用户 Tcl 使用的其他命令须由具体工具支持。
- 创建时，原输入文件按原字节复制到 `origin/`，解析出的五组值保存在 workspace 的 `home/params.toml`。修改项目输入文件后，使用新 workspace 读取新约束；单纯 `--resume` 不会重新导入。复制的原文件只是输入数据，不是交给时序工具的入口。
- 迁移旧 `[params.sdc]` 配置：把 `clock_list` 的行转换成 `create_clock` 命令，并把其余四个键改成上面的名称；删除 `ecc.toml` 中该表，让 `design.sdc` 指向新文件。不再通过 `ecc param set sdc.*` 填写约束。创建 workspace、`ecc check` 和 `--resume` 都会拒绝项目中的废弃参数；这不改变 workspace 已冻结的时序输入。
- 使用完整 SDC/Tcl 创建的旧 workspace 仍保留该冻结文件。阶段入口原样 `source` 它，再于 CTS 之前及 CTS 本身关闭传播时钟、CTS 之后开启传播时钟。这项兼容不允许新项目或新 workspace 输入完整 SDC。

### 1.8 没有时钟的设计（`flow.no_clock`）

组合电路没有时钟端口，用 `flow.no_clock = true` 运行。项目没有指明时钟时（没有 `design.sdc`，`design.clock_port` 为空），ECC 也会推断为无时钟。`ecc init` 生成的时序模板在 `clk` 上声明了时钟，所以这样建的项目需要两步：

```bash
ecc project set flow.no_clock true
ecc project unset design.sdc
```

ECC-FE 报告设计没有时钟（交接清单中 `clock_port_source: "none"`），且 `design.sdc` 仍是未改动的模板时，`ecc rtl import --from-fe` 会自动完成这两步。改动过的时序输入会保留，并给出警告。

无时钟模式下：

- 流程跳过 `preplace`、`diff_opt`、`diff_sizing`、`cts` 和 `timing_optimization`。CTS 之后的步骤没有时钟树是预期行为，不报为降级。
- `design.frequency_mhz` 是设计的延迟预算：每条从输入到输出的路径都必须在一个周期内完成，100 MHz 即 10 ns。未设置时，ECC 使用 100 MHz。`ecc check` 显示预算及其来源（`no_clock_budget_ns`、`no_clock_budget_source`）。
- 综合以该频率作为 ABC 延迟目标。
- 生成的约束用虚拟时钟检查设计：没有时钟源的 `create_clock -name VCLK -period <1000 / 频率>`，并对全部输入、输出设置相对它的 `set_input_delay 0` 和 `set_output_delay 0`。STA 给出输入到输出路径的 setup 和 hold 结果，检查清单据此判定通过或不通过。虚拟时钟没有时钟树，post-CTS 约束不对它做时钟传播。

### 1.9 KLayout GDS 签核（`flow.klayout_signoff`）

`harden` 之后，ECC 可以用 KLayout 完成并检查全掩模 GDS：`chip_finish`、`dummy_fill`、`gds_drc`、`density_check`、`gds_antenna` 和 `gds_lvs`。这些步骤需要 KLayout 和 PDK 的签核规则文件，因此只有项目显式开启时才会构建：

```bash
ecc project set flow.klayout_signoff true
```

- 未设置 `flow.klayout_signoff` 或设为 `false` 时，流程与以前一样在 `harden` 结束，运行中不会出现这六个步骤。
- 设为 `true` 时，这六个步骤在 `harden` 之后运行。仍可用 `flow.skip_steps` 跳过其中某一步，例如 `skip_steps = ["gds_lvs"]`。
- `skip_steps = []` 只表示没有额外跳过的步骤，并不会开启 KLayout 签核。
- 已开启的步骤在缺少 KLayout、PDK 规则文件或其处理模块时会失败，并在 ledger 中记录原因，绝不会静默通过。
- 该值必须是布尔值，其他值会被拒绝。

`gds_lvs.mode` 决定 LVS 如何对待标准单元：

- `transistor`（默认）逐个器件对比每个标准单元与 PDK CDL。
- `blackbox` 只按引脚对比标准单元，检查单元之间的连线（抽象 LVS，即 LibreLane 的默认做法）。适用于标准单元已单独验证，或某个单元的 CDL 与版图的器件折叠方式不一致时。

```bash
ecc param set gds_lvs.mode blackbox
```

## 2. 公共配置：db_ecc.json

所有 ecc 工具步骤共用。每个步骤启动时先用它把 LEF/DEF/网表/LIB 载入内存数据库（subflow 的 "load data" 阶段）。`INPUT.def_path/verilog_path` 与 `OUTPUT.output_dir_path` 三个字段**每步运行前被重写**，实现步骤间文件链。

| 字段 | 示例值（harden 步运行时） | 来源 | 含义 |
|---|---|---|---|
| `INPUT.tech_lef_path` | `…/prtech/techLEF/N551P6M_ecos.lef` | PDK | 工艺 LEF（层定义/规则） |
| `INPUT.lef_paths` | `[SVT_lef, LVT_lef, HVT_lef]` | PDK | 标准单元 LEF（抽象）；IO LEF 需通过 `pdk.lefs` 配置 |
| `INPUT.def_path` | `NN_sta_ecc/output/gcd_sta.def.gz` | 每步重写 | 输入 DEF（上一步版图） |
| `INPUT.verilog_path` | `NN_sta_ecc/output/gcd_sta.v.gz` | 每步重写 | 输入门级网表 |
| `INPUT.lib_path` | SVT/LVT/HVT SS 库 | PDK | 公共时序库；Yosys 综合阶段排除 HVT |
| `INPUT.sdc_path` | `origin/pre_CTS/TYP_25_TYPICAL.tcl` | workspace | 默认生成的时序入口；各步骤选择相应阶段和场景 |
| `INPUT.spef` | `""` | PDK/workspace | 预置寄生文件（RCX 前一般为空） |
| `OUTPUT.output_dir_path` | `NN_harden_ecc/output` | 每步重写 | 本步骤产物输出目录 |
| `LayerSettings.routing_layer_1st` | `MET2` | 参数 `route.bottom_layer` | 首个可用绕线层（影响数据库层设置） |

## 3. synthesis（Yosys）

无 JSON 配置。Yosys 由两段 Tcl 驱动：`script/yosys_synthesis.tcl`（综合主脚本）+ `data/global_var.tcl`（每次运行生成，即本步骤的"配置文件"）。内容取自真实运行：

| Tcl 变量 | 示例值 | 来源 | 含义 |
|---|---|---|---|
| `top_design` | `gcd` | `ecc.toml design.top` | 综合顶层模块 |
| `clk_freq_mhz` | `100` | 参数 `design.frequency_mhz` | 目标频率（换算 `clk_period_ps` 供时序驱动综合） |
| `use_slang` | `false` | 运行时探测 | 是否用 slang 前端读 SystemVerilog（默认 Verilog 模式） |
| `slang_extra_args` | `[]` | 参数 `synthesis.slang_args` | 追加到 `yosys read_slang` 的额外命令行参数（如 `--ignore-assertions` 或 `--unroll-limit=100000`） |
| `rtl_file` | `[origin/gcd.v]` | `ecc.toml design.rtl` / filelist | RTL 源文件列表 |
| `final_netlist_file` | `output/gcd_synthesis.v.gz` | 步骤调度 | 输出门级网表（供 floorplan） |
| `golden_netlist_file` | `output/gcd_Synthesis_golden.v` | 步骤调度 | 最后一次网表变换之后写出的映射网表副本；没有 LEC 步骤读取它（`lec@synthesis` 读取 RTL，其他 LEC 读取综合网表） |
| `final_netlist_sim_file` | `…_sim.v.gz` | 步骤调度 | 仿真用网表（含 SDF 相关信息） |
| `synth_stat_json` / `synth_check_rpt` 等 | `report/`、`feature/` 下 | 步骤调度 | 统计与检查报告输出 |
| `keep_hierarchy` | `false` | 模板 | 是否保留模块层级 |
| `dont_use_cells` | `[BENCX* … ICG*]` | PDK/模板 | 综合禁用单元（通配符） |
| `tie_low_cell/port` | `TIELOX1_9TSVT` / `Y` | PDK | 低电平约束单元及输出端口 |
| `tie_high_cell/port` | `TIEHIX1_9TSVT` / `Y` | PDK | 高电平约束单元及输出端口 |
| `abc_driver_cell` | `BUFX0P5_9TSVT` | PDK | ABC 映射假设的驱动单元 |
| `abc_load` | `200.0` | PDK | ABC 映射负载电容（fF） |
| `lib_stdcell_list` | SVT/LVT | PDK（排除 HVT） | 传给 ABC、DFF 和 clockgate 的库列表；`pdk.libs` 中配置的 IO 库也会传入，不额外排除 |
| `lib_list` | SVT/LVT | PDK / workspace DB | 通过 `read_liberty -lib` 读取的模型库；配置 IO 库后用于识别已有 IO 实例，HVT 仍不加载 |
| `tmp_dir` | `Synthesis_yosys/data/tmp` | 步骤调度 | 中间文件目录 |

ICS55 默认加载标准单元。使用 3.3 V GPIO 时，在 `[pdk.overrides]` 中把
`IP/IO/lef/IC055L_GPIO3P3V_CDG_6M.lef` 加入 `lefs`，把
`IP/IO/liberty/ic055l_gpio3p3v_cdg_ss_v1p08_v2p97_125c_nldm.lib` 加入 `libs`。
覆盖会替换整个列表，两个列表都要保留标准单元文件。Sizer 要求每个 Liberty 单元
均有对应的 LEF master。CTS、setup Sizer 和综合后 STA 从 `libs` 取得 IO 库。
最终 STA 和 hold Sizer 使用 §13 的 `sta.liberty`。

可通过 `synthesis.strategy` 参数（默认 `DELAY 4`，可选 `DELAY 0`–`11`、`AREA 0`–`8`、`BALANCE 0`–`7`）经 `global_var.tcl` 控制 Yosys/ABC 综合策略；未显式设置该参数时，仍兼容回退读取环境变量 `YOSYS_SYNTH_STRATEGY`。

## 4. floorplan（ecc-tools）

三个 ECC 阶段共享 `floorplan_ecc.json`。`pre_floorplan` 标记已配置的时钟网络，并用 `floorplan_ecc_simple.json` 建立初始布局。iFP 宏摆放使用步骤目录 `data/macro/` 下的配置副本。两个副本均清空 `macro_placer.file_path`。自动摆放通过 `tcl_save` 写出 `config/macro_location.tcl`，手工摆放则在配置刷新时生成该文件（见 §1.5）。

`post_floorplan` 将 `macro_placer.file_path` 指向交接文件，随后完成 tracks、IO pin、tap cell、PDN、输出和分析。交接文件与 iFP 输出一致时，ECC 使用 `floorplan_ecc_post.json`，默认启用自适应间距、动态摆放 halo 和单层布线阻挡，并在本次运行中将 `macro_routing_halo` 设为零。手工摆放使用配置的 halo。刷新配置时，ECC 移除 `macro_placer.mode`，仅通过 `macro_placer.file_path` 选择宏位置来源，不修改 IO placer 的模式。

### ifp（iFP 布图引擎）

| 参数 | 默认 | 含义 |
|---|---|---|
| `temp_directory_path` | 前后两个阶段使用 `data/fp`，宏摆放使用 `data/macro` | 步骤目录下的 iFP 中间数据目录 |
| `thread_number` | 16 | 并行线程数 |

### macro_placer（宏摆放）

| 参数 | 默认 | 含义 |
|---|---|---|
| `file_path` | `""` | `post_floorplan` 通过此字段读取 `config/macro_location.tcl` |
| `macro_placement_halo` | 3.0 | 宏单元布置 halo（µm，禁止标准单元靠近的范围） |
| `macro_routing_halo` | 3.0 | 宏单元绕线 halo（µm，禁止绕线的范围） |

### die_builder（die/核心区域规划）★ 用户参数作用区

| 参数 | 默认 | 含义 |
|---|---|---|
| `mode` | `die_util` | 布图模式：`die_util`=按利用率反推尺寸；`die_size`=直接给 die 尺寸 |
| `site_name` | PDK → `SC9T_site` | 标准单元行 site 名 |
| `margin.left/right/top/bottom_micron` | 参数 `floorplan.core_margin` → 2.0（ICS55 的 `io_cell` 模式为 140.0） | core 到 die 边缘留白（µm） |
| `die_util.aspect_ratio` | 参数 `floorplan.aspect_ratio` → 1.0 | core 宽高比 |
| `die_util.utilization` | 参数 `floorplan.core_util` → 0.4 | core 利用率（单元面积/核心面积） |
| `die_size.width/height_micron` | 100.1 / 246.6 | `mode=die_size` 时的 die 尺寸（`die_util` 模式下不生效） |

### io_placer（IO 引脚或 IO cell 排布）

| 参数 | 默认 | 含义 |
|---|---|---|
| `mode` | `auto` | `auto` 自动摆放 IO 引脚；`file` 从 `file_path` 读取 IO 引脚位置；`io_cell` 自动摆放 IO pad 单元 |
| `file_path` | `""` | `mode=file` 时使用的 IO 引脚位置文件 |
| `io_layer_list` | `["MET3","MET4"]` | IO 引脚允许的金属层 |
| `io_cell.mode` | `auto` | `auto` 由 iFP 自动摆放 IO ring；`file` 按 `io_cell.file_path` 摆放每个 ring 单元 |
| `io_cell.file_path` | `""` | `io_cell.mode=file` 时必填：IO cell 摆放文件（绝对路径） |
| `io_cell.definition` | `{}`（ICS55 的 `io_cell` 模式内置默认定义） | 内联 IO ring 定义（corner、电源组、ring 单元、filler 及 bondpad 规则） |
| `io_cell.definition_file_path` | `""` | 可选外部 IO 定义 JSON（绝对路径）；非空时覆盖内联 `io_cell.definition` |
| `io_cell.power.target_group_spacing` | 1000.0 | 沿每条芯片边相邻 IO 电源组的最大物理间距（µm），必须大于 0 |
| `io_cell.power.max_signals_per_group` | 16 | 单组 IO 电源最多承载的信号 IO 数量（SSO 约束），`0` 表示关闭 |
| `io_cell.power.min_groups_per_side` | 1 | 每条边最少摆放的 IO 电源组数 |
| `io_cell.power.groups_per_side` | `{}` | 可选显式覆写每边电源组数（`{"all": N}` 或 `{"bottom"/"right"/"top"/"left": N}`） |
| `io_cell.vss_filler.enable` | `false` | 使用未打线的 VSS 接地 IO 单元替代宽 IO filler 间隙（禁邻边界与零头保留常规 filler） |
| `io_cell.vss_filler.master` | `""` | `vss_filler` 使用的接地 IO 单元名；留空时自动取当前 IO 定义中的核心地单元 |
| `io_cell.vss_filler.connect_to_core` | `true` | 将落在 Core / Power Ring 投影范围内的 VSS filler 单元自动连入核心 `VSS` Ring 或 Mesh |
| `io_cell.auto_resize.enable` | `true` | IO ring 放不下时，允许 iFP 扩大 die |
| `io_cell.bond_pad.enable` | `false` | 在 `pre_floorplan` 原生摆放 wirebond 焊盘单元（开启时自动补齐 PDK bondpad LEF 并适配边距） |
| `io_cell.bond_pad.spread_for_single_row` | `false` | 为 `true` 时在周长允许下插入 filler 以适配单排焊盘；默认 `false` 保持功能 IO 紧邻并使用交错双排焊盘 |
| `io_cell.bond_pad.exclude_instances` | `[]` | 原生摆放焊盘时跳过打线的 IO 实例名列表 |

通过 CLI 为项目配置自动 IO-cell 摆放：

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.io_placer.mode=io_cell \
  --set floorplan.io_placer.io_cell.power.target_group_spacing=1000 \
  --set floorplan.io_placer.io_cell.auto_resize.enable=true
```

这些参数由 `pre_floorplan` 和 `post_floorplan` 共享。修改已有 workspace 时，
追加 `--workspace <名称>`，再从 `pre_floorplan` 重跑。ICS55 的 `io_cell` 模式
直接在 `floorplan_ecc.json` 的 `io_placer.io_cell.definition` 中内置了完整 9T IO
与焊盘定义，四侧核心边距默认 140 µm（开启 `io_cell.bond_pad.enable` 时自动提升为
150 µm，同时配置 `pdn_generator.ring` 时提升为 165 µm）。使用外部定义文件时，请将
`floorplan.io_placer.io_cell.definition_file_path` 设为绝对路径，并核对
`floorplan.pdn_generator.global_connect` 中的电源网络和引脚。请加载配套的
IO LEF 和 Liberty（§3），并在 RTL 中实例化信号 IO 单元。

`auto` 模式下，iFP 按网表顺序把信号 pad 轮流分到各边（下、右、上、左），
再在其间补上电源组和 filler。若要指定每个 pad 的位置，请用文件摆放 ring：

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.io_placer.mode=io_cell \
  --set floorplan.io_placer.io_cell.mode=file \
  --set "floorplan.io_placer.io_cell.file_path=/absolute/path/io_ring.txt" \
  --set floorplan.die_builder.mode=die_size \
  --set floorplan.die_builder.die_size.width_micron=1200 \
  --set floorplan.die_builder.die_size.height_micron=1200
```

文件每行一个 ring 单元，`#` 之后为注释：

```text
# instance   edge    offset_um  [master]  [orient]
u_pad_clk    bottom  120.0
IO_VDD_B0    bottom  150.0      PVDD1
FILL_B0      bottom  180.0      PFILL10
```

- `edge` 取 `bottom`、`right`、`top` 或 `left`。`offset_um` 从该边起点的
  角逆时针计量：下边从左、右边从下、上边从右、左边从上。每边第一个单元从
  corner 单元的尺寸处开始。
- 网表中的 pad 只需写实例名；网表中没有的单元（电源 pad、ring 单元、filler）
  还需写 master。`orient` 默认取该边的方向。
- 四个 corner 由 iFP 自动摆放。每边的单元须从角到角完整覆盖、无空隙或重叠，
  电源 pad 须符合定义文件中的组顺序和目标间距，网表中的每个信号 pad 都必须出现。
- 文件模式会关闭 `io_cell.auto_resize`，因此请固定 die 尺寸
  （`die_builder.mode=die_size`）。简便做法：先用 `auto` 跑一次，再从其
  floorplan DEF 中复制摆放结果和 die 尺寸。

ECC 在 `pre_floorplan` 和 `post_floorplan` 之前检查：文件模式要求
`floorplan.io_placer.mode=io_cell` 且文件存在；文件内容由 iFP 检查。

核心与 IO 使用不同电源（如 VDD/VSS、VDDIO/VSSIO）时，还须明确哪组已声明的
网络供给核心 rail 和 stripe：

```bash
ecc param apply --project "$PROJECT_DIR" \
  --set floorplan.pdn_generator.core_power_net=VDD \
  --set floorplan.pdn_generator.core_ground_net=VSS
```

ICS55 的 `io_cell` 模式默认使用 `VDD` 和 `VSS`。自定义核心电源网名需与
`global_connect` 一致。多电源域时 iFP 要求显式指定核心电源和地。
修改已有 workspace 时加 `--workspace NAME`。

`floorplan.pdn_generator.source_mode` 控制 `post_floorplan` 如何导出
`power.ploc`：`"mesh"`（纯核模块默认）导出顶层条带交点；`"io_pads"`（ICS55 v2
`io_cell` 模式默认）仅导出 `io_cell_definition.json` 中（`power_members`/
`power_groups` 或可选 `pad_sources`）显式声明了 `"source": {"layer", "anchor_um"}`
（单元局部坐标）的外部供电焊盘落点（自定义定义文件需同步补充 `"source"` 或改设
`source_mode`）；`"external"` 跳过原生 `power.ploc` 生成（若同时运行 `emir`
则需显式设置 `emir.ploc_file_path`）。

### phy_placer（物理单元插入）

| 参数 | 默认 | 含义 |
|---|---|---|
| `well_tap.cell_name` | PDK → `TAPX1_9TSVT` | well tap 单元 |
| `well_tap.distance_micron` | 58.0 | tap 插入间距（µm，满足阱接触规则） |
| `side_endcap.left/right_cell_name` | PDK → `TAPX1_9TSVT` | 行首/行尾 endcap 单元 |
| `edge_endcap.top/bottom_cell_name_list` | FILLCAP/FILL 系列 | die 上下边缘 endcap 备选单元（按宽度择优） |
| `boundary_tap.top/bottom_cell_name_list` | 同上 | die 边界 tap 备选单元 |
| `boundary_tap.rule_micron` | 30.0 | 边界 tap 插入规则距离（µm） |

### pdn_generator（电源网络）

ICS55（`pdk.name = "ics55"`）设置 `floorplan.io_placer.mode = "io_cell"` 时，
默认采用拼片顶层和 MPW 的电源层配置：在下表的 MET4/MET5 网格上增加
T4M2（线宽 6、周期 16、偏移 0.5 µm）和 RDL（线宽 35、周期 90、偏移 50 µm），
同时增加 MET5–T4M2、T4M2–RDL 连接。IO-pin/MPC-core 和其他 PDK 的默认值不变。

显式设置的 `floorplan.pdn_generator.stripe`、`connect_layers` 列表分别替换对应
默认值，不会被自动追加。`ecc param show` 显示当前模式的默认配置；新建 workspace、
刷新及两个 floorplan 步骤使用同一规则。切回 `auto`/`file` 时，未覆盖的字段恢复
核心默认值。不修改子宏 LEF 或内部电源网，也不关闭原生电源连通性检查。

| 参数 | 默认 | 含义 |
|---|---|---|
| `global_connect` | VDD → VDD、VNW，VSS → VSS、VPW | 电源/地网络与单元引脚的全局连接声明（`is_power` 区分电源/地） |
| `rail`（MET1, 0.3 µm） | 见默认 | 标准单元行电源轨的层和宽度 |
| `ring` | `[]` | 核心电源环列表（`layers`、`core_offset_micron` 或 `pad_offset_micron`、可选 `name` / `nets` / `extend_to_boundary`） |
| `stripe`（MET4/MET5） | 宽 1.0、间距 16.0、偏移 0.5 | 电源条带：层/宽度/间距（pitch）/偏移（µm），配置 `ring` 时可通过 `extend_to_ring`（单环填 `true`，多环填环名）延伸至电源环 |
| `connect_layers` | MET1–MET4、MET4–MET5 | 相邻层电源过孔连接对 |

## 5. DreamPlace 配置（placement、diff_sizing、legalization 和可选的宏摆放）

每个步骤由 workspace 基线 `config/dreamplace_ecc.json` 和自己的取值（§1.6）解析出 `<step dir>/config/dreamplace_ecc.json`，再设置 `def_input`、`verilog_input`、`result_dir`。选择 DreamPlace 自动摆放宏时，`macro_placement` 使用 `NN_macro_placement_ecc/data/macro`；placement 读取 post-floorplan 输出并使用 `NN_placement_dreamplace/data/pl`；`diff_sizing` 与其他 DreamPlace 步骤一样解析自己的步骤文件（带有自己的 diff-sizing 默认值）；legalization 读取 CTS 输出并使用 `NN_legalization_dreamplace/data/pl`。下表按功能列出 JSON 参数。默认值来自模板，星号（`*`）表示对应的用户参数。

### 输入输出

| 参数 | 默认 | 含义 |
|---|---|---|
| `aux_input` | `""` | Bookshelf aux 输入（可选，一般用 LEF/DEF） |
| `lef_input` | PDK tech LEF + 单元 LEF | LEF 输入列表 |
| `def_input` | 每步重写 | 输入 DEF |
| `verilog_input` | 每步重写 | 输入门级网表 |
| `result_dir` | 每步重写 | 结果输出目录 |
| `base_design_name` | 设计名（gcd） | 结果文件命名基名 |
| `route_info_input` | `default` | 绕线信息输入（拥塞预估用） |

### 流程开关（哪些阶段生效）

| 参数 | 默认 | 含义 |
|---|---|---|
| `global_place_flag` | 1 | 执行全局布局 |
| `legalize_flag` | 1 | 执行合法化 |
| `detailed_place_flag` | 1 | 执行详细布局 |
| `enable_fillers` | 0 | 独立布局阶段不插入 filler |
| `routability_opt_flag` | 1 `*place.routability_opt_flag` | 绕线拥塞驱动的布局优化 |
| `timing_opt_flag` / `timing_eval_flag` | 0 / 1 | 旧版时序优化开关关闭；启用时序评估 |
| `macro_place_flag` | 0 | 由 DreamPlace 执行 `macro_placement` 时启用 |
| `plot_flag` / `get_congestion_map` / `evaluate_pl` | 1 / 0 / 0 | 出图 / 拥塞图导出 / 布局评估 |
| `dump_global_place_solution_flag` / `dump_legalize_solution_flag` | 0 | 导出中间解 |

### 全局布局核心（★ 主要调优区）

`place.timing_grad_balance_target_ratio` 默认 0.01，在 legacy direct-loss placement
首次启用 timing 梯度时，根据 timing 与 wirelength 梯度的 L1 范数初始化
外层 timing 权重，之后沿用该权重。设为 0.0 可关闭平衡，保留外层权重 1.0。
它是初始梯度比例目标，不是直接将 WNS/TNS 系数乘以 0.2。
独立 `size_only` sizing 不初始化坐标梯度平衡；显式配置仍优先于默认值。
`place.timing_grad_balance_reset_on_restart` 默认值为 `0`，inflation/GP
restart 后保留当前 timing 权重及缓存的 balance 状态；设为 `1` 时每次 restart
后重新初始化 timing balance 权重。

GP 内 sizing 窗口的系数策略使用一个参数 `place.timing_opt_coefficients`。
默认固定为 WNS/TNS/cap/slew = 500/5/1/1，窗口外层 α=1。
以下 `ecc.toml` 配置与默认值一致：

```toml
[params.step.placement.place.timing_opt_coefficients]
mode = "fixed"
wns = 500.0
tns = 5.0
slew = 1.0
cap = 1.0
```

固定模式必须提供四个非负有限数值，窗口内外层 timing 权重固定为 1.0，
四个值直接作为实际权重；继承模式沿用 placement 的实时系数和外层 α。
该策略只在 GP 内 S 轮期间覆盖系数及外层权重，正常或异常退出均恢复；独立 `diff_sizing`
继续使用自己的配置。窗口报告的 `sizing.coefficients` 保存实际使用值。
切回继承模式时只需将 `mode` 改为 `"inherit"`；可保留固定预设的四项数值，
继承模式始终使用 placement 实时值。

独立 S50 使用单独的 `place.diff_sizing_coefficients`，默认 WNS/TNS/cap/slew
也是 500/5/1/1。该参数只在 `diff_sizing` 步骤生效，外层 timing 权重固定为 1，
不继承 placement 的实时系数或外层 α，也不影响 GP 内 S10 窗口。
只覆盖部分字段时，其余字段保留原有配置（未配置则使用默认值）；数值必须非负且有限。
例如单独调整 S50 为 1000/10/1/1：

```toml
[params.step.diff_sizing.place.diff_sizing_coefficients]
wns = 1000.0
tns = 10.0
cap = 1.0
slew = 1.0
```

新建 workspace 也可使用
`ecc run --set 'diff_sizing:place.diff_sizing_coefficients={"tns":10.0}'` 单独覆盖 TNS。
已有 workspace 使用
`ecc param set diff_sizing:place.diff_sizing_coefficients '{"tns":10.0}' --workspace NAME`。
S50 继续使用 RRR=3、padding=0 和最终 legalization；placement bin 使用 256×256
预设并进行自适应计算，计算上限仍为 512×512，GR route grid 跟随该自适应 bin
并按 die aspect ratio 调整。

`diff_opt` 是 placement 之后、`diff_sizing` 之前的可选独立步骤，用来替换新 workspace
步骤。新建 workspace 默认跳过该步骤，仍执行独立的 `diff_sizing`。
通过项目 `ecc.toml` 的一个参数即可开启：

```toml
[flow]
skip_steps = []  # 开启 diff_opt；默认值为 ["diff_opt"]
```

`skip_steps` 是完整跳过列表；若另有需跳过的步骤，请保留在列表中。
已有 workspace 按保存的 ledger 续跑；切换策略需新建 workspace 或使用 `--overwrite`。

`skip_steps`（`ecc.toml`、`home/params.toml` 以及 `project.json` 的
`workspaces[].skip_steps`）可以列出 rtl2gds 链上的任意步骤，不再限于 `diff_opt`、
`post_route_lec` 和 `timing_optimization`；接受 `synth`、`cts`、`TimingOpt` 等别名，未知步骤名仍被拒绝。
`lec` 不是链上的步骤（LEC 用 `insert_steps` 插入）；列出的 `lec` 会被忽略，已有文件照常可用。
缺省该键时取代码默认值 `["diff_opt"]`；`[]` 运行全部步骤。选择能否运行由步骤能力决定——
每个步骤必需的设计数据、可选使用的设计数据及其产出：

- 启用的步骤缺少必需的设计数据属于配置错误：`ecc check`、`ecc run` 与 workspace 创建都会拒绝，
  修复提示会列出需重新启用的被跳过步骤（同时跳过 `legalization` 与 `timing_optimization` 时报
  `routing requires legal; enable timing_optimization or legalization`）。
- 步骤只缺少可选数据时以降级结果运行，并报 `flow_step_degraded` 警告。跳过 `cts` 时警告
  `route runs with degraded results without clock_tree; enable CTS`（`sta`、`power_analysis`、
  `harden` 同理）；跳过 CTS 后的布线与 STA 使用 CTS 之前的（理想时钟）时序约束。
- preset 的最后一步是 flow 目标，不能跳过（`rtl2gds` 为 `harden`，`syn_sta` 为 `synthesis`）；
  显式的范围起点（`home/params.toml` `[flow] start`、`ecc run --from`、`project.json`
  `start_step`）同样不能跳过。preset 的首步可以跳过：跳过 `synthesis` 后，运行从
  `pre_floorplan` 进入，使用声明的 `[design] netlist`（postSynthesis 输入模式）；入口步骤的输入照旧检查。
- 跳过签核检查步骤（`drc`、`lvs`、`sta`）即没有签核证据：`ecc signoff check` 将该门禁报告为
  `unknown`，绝不会报 pass。

`[flow] insert_steps` 在某个构建设计的步骤之后插入一次 LEC 检查：
`insert_steps = ["lec@synthesis", "lec@cts"]`。它可以跟在 `synthesis` 到 `routing` 之间的任何步骤之后
（`filler` 之后已有 `post_route_lec`）；LEC 是唯一可以插入的步骤，因为它不修改设计。插入的步骤命名为
`lec@<step>`（如 `lec@timing_optimization`），与该步骤同进退。`lec@synthesis` 比较 RTL
与综合后的网表（kepler-formal SEC）；其他插入的检查把该步骤的网表与 `post_route_lec` 的 golden 网表
比较（见 §11）。它属于 workspace 的 flow 目标
（`home/params.toml`），增加或删除都需要 `--overwrite` 或新 workspace；它只能在 `ecc.toml` 中声明。
详见用户指南 §8.6。

`ecc flow status` 列出 preset 的步骤并检查所选组合（`--enable`/`--disable`/`--insert`/`--remove`
只试算，不写入 `ecc.toml`）；`ecc flow edit` 在终端勾选列表中选择步骤（`i` 插入 LEC），或直接应用
这些参数（以及 `--max-parallel-steps N`），经确认（或带 `--yes`）后把 `[flow]` 的 `preset`、
`lec_engine`、`skip_steps`、`max_parallel_steps` 显式写回，插入了 LEC 时再写出 `insert_steps`。
详见用户指南 §8.6。

`ecc.toml` 的 `[flow] max_parallel_steps` 取正整数（默认 4），限制 `ecc run` 同时执行同一阶段
（`ecc flow status` 的 `#` 列）内多少个互相独立的步骤；`1` 表示逐个运行。引擎的内存限流（每个步骤至少
预留 4 GB，并保留 20% 的可用内存作为余量）可能把并行数进一步压低。该值只在运行时读取：不会写入
workspace（`home/params.toml` 与 `home/flow.json` 都不含它），也不会改变已有 workspace 被视为选择了
哪些步骤。`ecc config` 会以 `flow.max_parallel_steps` 显示它。

启用后，`diff_opt` 从上一阶段的 DEF/Verilog 开始，只支持 placement parasitic，
并可以执行 discrete sizing、candidate buffering 或二者交错：每个 segment 保留三个候选位置，
使用 ICS55 的 BUFX8_9TLVT、BUFX12_9TLVT、BUFX16_9TLVT、BUFX24_9TLVT 四档 buffer，
每轮每条 net 最多接受一个动作，再按全局梯度收益排序选取配置比例的 net。
启用后的默认 joint 配置为下例的十组 S1+B1，权重均为 500/5/1/1。
每轮 buffering 的选择比例为 0.1%。buffer 实体化后完整刷新拓扑，
使用 padding=0 做 geometry-only legalization，并保存新的 DEF/Verilog 和终态 hard STA。
该步骤不执行 GP，按三元组顺序执行离散 sizing 或 buffering。
每个子阶段使用自己的目标恢复最佳状态，不复用 placement 的外层 α。
当前 PDK 必须包含上述四个 master；缺少时会明确报错。

流程通过有序三元组配置。第一个字段是 `sz` 或 `bf`，第二个字段是离散 round 数，
第三个字段按 `wns, tns, slew, cap` 排列：

```toml
[params.step.diff_opt.place]
diff_optimization_mode = "joint"
diff_optimization_flows = [
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
  ["sz", 1, [500.0, 5.0, 1.0, 1.0]],
  ["bf", 1, [500.0, 5.0, 1.0, 1.0]],
]
```

上例是启用 `diff_opt` 后的默认配置，即十轮 S1+B1。列表只执行一次，S1+B1 的重复由列表显式表示；
每个 S phase 执行一次离散 sizing，每个 B phase 执行一次 buffering。
切换为 sizing-only 或 buffering-only 时，应同时将 flow 列表改为对应动作；
JSON 中也可设为 `null`，分别使用该模式的 S50 或 B10 简写。

`diff_opt` 固定使用 placement 寄生参数，输入 GGR/RRR、route grid、
route-extracted SPEF 或 post-route RC 会直接报错。请使用 `place.diff_optimization_mode` 与 `place.diff_optimization_flows` 配置；不再支持旧的 `diff_buffering_*` 参数。
buffering-only `diff_opt` 的兼容别名。

在 `skip_steps` 中移除 `diff_opt` 后，可以用
`ecc run --project PROJECT --workspace NAME --from diff_opt --to diff_opt`
单独执行；结束范围改为 `--to diff_sizing` 则继续做独立 GR S50。
workspace 使用
启用 `diff_opt` 时执行 `diff_opt → diff_sizing` 两个独立步骤。

placement 的 sizing 窗口和 `diff_opt` 的 `sz` 阶段也默认使用 LUT action，
并以 `place.timing_sizing_action="quad"` 在四个方向（`size_up`、`size_down`、`vt_slowdown`、`vt_speedup`）中选一。
轮数、共享预算和系数沿用各自配置；该参数可显式设为 `up` 或 `down`。
独立 `diff_sizing` 使用自己的 phase 链，其显式 action 优先。

独立 S50 的连续 sizing step 数由 `place.diff_sizing_continuous_steps` 控制，默认值为 0。
它表示投影到合法 cell 之前执行的 continuous real-size step 数；设为 0 会直接使用
输入 master 的 logits 进入 `discrete_gradient_topk`，设为 3 则执行 3 个连续 sizing
step 后再投影到合法 cell 并切换到离散 sizing。

`place.timing_action_gradient_mode` 选择独立 sizing 的梯度路径：默认
`lut_action`，使用四方向 LUT action backward，并为每个被选中的实例提交一个
合法的 size/VT neighbor；`off` 可回退到原路径。该模式目前要求
`diff_sizing_continuous_steps=0`，使用 real-size 坐标，并以 S50 stage 的迭代数作为
离散 action 轮数。该模式要求活动的 ECC-Tools 扩展导出与 cap table 同序的
`flat_lib_pin_names`；只修改源文件不够，必须重新编译并加载与当前 Python
版本匹配的扩展。placement 的 sizing 窗口、`diff_opt` 的 sizing 和独立
`diff_sizing` 均默认使用该梯度路径。
由于默认已开启，若要设置 `diff_sizing_continuous_steps>0`，需显式把
`timing_action_gradient_mode` 设为 `off`。

独立 `diff_sizing` 的 RC 来源由 `place.diff_sizing_timing_rc_mode` 控制，
默认 `gr`，可选 `placement` 或 `gr`。`placement` 使用 placement 寄生参数，
不创建 GR session，也不执行 RRR/terminal GR STA；`gr` 保持原有冻结 GR
snapshot + RRR3 路径。显式设置 `place.timing_rc_mode` 也会作为该步骤的
兼容入口，专用参数优先。

`place.diff_sizing_optimization_flows` 可把一个 `diff_sizing` 步骤组织成
有序的 action phase 链，每项格式为：

```text
[action, rounds, [wns, tns, slew, cap], selection_percent]
```

`action` 为 `quad`、`up` 或 `down`：`quad` 在四个方向中选一个，`up` 只在
`size_up`/`vt_speedup` 中二选一，`down` 只在 `size_down`/`vt_slowdown` 中二选一。
`selection_percent` 是每轮参与选择的 sizeable instance 百分比，范围 `(0, 100]`；
例如 `1` 表示 1%，`0.1` 表示 0.1%。每个 phase 使用自己的轮数和系数，phase
按列表顺序执行；stage iteration 会自动等于各 phase 轮数之和。默认 `null`
在独立 `diff_sizing` 的 `lut_action` 模式下展开为单个 `quad` phase：50 轮，
每轮四方向共享 1% 预算，系数读取 `diff_sizing_coefficients`
（默认 `[500, 5, 1, 1]`）。生成的步骤配置等价于：

```toml
[params.step.diff_sizing.place]
diff_sizing_optimization_flows = [["quad", 50, [500, 5, 1, 1], 1.0]]
```

显式提供 phase 链时使用链内的系数和预算；如需限制方向，可显式配置 `up` 或 `down`。
`timing_action_gradient_mode=off` 仍使用原有路径，不能指定 action phase 链。

自定义链示例：

```toml
[params.step.diff_sizing.place]
diff_sizing_optimization_flows = [
  ["up", 10, [500, 5, 1, 1], 1],
  ["down", 1, [500, 5, 1, 1], 0.1],
  ["quad", 10, [500, 5, 1, 1], 1],
]
```

`place.timing_action_score_objective` 控制局部 LUT action 分数微分的对象，默认
`loss`，即沿用 `place.diff_sizing_coefficients` 的加权目标；默认
`timing_objective_lane=timing_slew_cap`，因此 WNS/TNS 与 cap/slew 权重都会
进入目标；如需只比较 WNS/TNS，可设为 `timing_only`。`tns` 或 `wns` 可改为只对
单一指标求导。该参数只影响 action 排序分数，不改变最终提交后的真实 STA 评估。

`place.timing_coeff_growth_factor` 控制每次 GP density-weight 更新时，WNS/TNS
系数共同乘上的倍率，默认 `1.0`（不增长）；设为大于 `1.0` 的值（如 `1.01`）逐次增长，设为 `0.99` 则逐次衰减。
倍率必须为正的有限数值，累计增长最多为 placement 起始 WNS/TNS 系数的
`1000` 倍；slew/cap 和 norm 外层权重沿用各自设置。
窗口的继承模式读取增长后的实时系数，固定模式使用指定值；独立
`diff_sizing` S50 的 `size_only` 模式跳过这项增长。新建 workspace 可通过
`ecc run --set placement:place.timing_coeff_growth_factor=1.0` 或 `ecc.toml` 的
`[params.step.placement.place] timing_coeff_growth_factor = 1.0` 配置；已有 workspace 使用
`ecc param set placement:place.timing_coeff_growth_factor 1.0 --workspace NAME`。

`place.timing_aggregation_mode` 控制 AAT/RAT 传播以及 endpoint rise/fall 和
timing-check 候选的聚合方式：默认 `smooth` 使用 LSE，`hard` 使用 max/min。
`place.timing_aggregation_tau_ps` 是正的平滑温度，默认 2.0 ps；越小越接近硬
max/min，越大梯度分配越平滑。`smooth` 下 endpoint WNS/TNS 使用聚合后的
soft slack，并继续对 endpoint slack 做负值截断后求和；`hard` 保持硬 min/max。
`place.timing_metric_scope` 控制哪些 max timing check 进入 placement 的
WNS/TNS。默认 `setup_plus_recovery` 同时包含普通 setup 和异步 recovery；
`setup_only` 用于显式对照并排除只有 recovery 的端点。两种模式下 STA
backend 都会导出 recovery check。
例如，在 `ecc.toml` 中设置：

```toml
[params.step.placement.place]
timing_aggregation_mode = "smooth"
timing_aggregation_tau_ps = 2.0
timing_metric_scope = "setup_plus_recovery"
```

| 参数 | 默认 | 含义 |
|---|---|---|
| `target_density` | 0.4 `*place.target_density`（模板 0.4） | 目标布局密度（越低越松、越利绕线） |
| `stop_overflow` | 0.1 `*place.stop_overflow` | 溢出收敛阈值，达标即停 |
| `overflow_reference_mode` | `initial` | overflow 面积归一化模式：`initial` 固定 GP 起始面积；`ordinary` 保留原 PR 的面积发布行为，有联合面积时使用 native + virtual，否则沿用 PlaceDB 面积。均不含 filler；归一化值也用于 gamma 和基于 overflow 的调度 |
| `density_weight` | 8e-05 | 密度项初始权重（自动调整的起点） |
| `inflation_density_weight_scale` | 0.1 | inflation 后按 Xplace 的 `||∇WL||₁ / ||∇density||₁` 重启密度权重时的倍率，默认 `0.1` 复现 DreamPlace 历史重启比例；设为 `1.0` 直接使用归一化比例，设为更小值（如 `0.001`）可让重启后的密度力更柔和 |
| `inflation_filler_consumption_mode` | `filler_first` | routability inflation 消耗空白区域的方式：`filler_first` 先缩小 filler，filler 用尽后才提高 target density；`proportional` 按同一比例缩小 filler 和其他空白区域；`capacity_only` 保留 filler，直到达到布局区域容量上限 |
| `timing_coeff_growth_factor` | 1.0 `*place.timing_coeff_growth_factor` | GP density-weight 更新时 WNS/TNS 系数的共同倍率；1.0 停止增长，`size_only` 不应用 |
| `timing_grad_balance_target_ratio` | 0.01 `*place.timing_grad_balance_target_ratio` | direct-loss placement 初始 timing / wirelength 梯度 L1 范数比例目标；0.0 关闭 |
| `timing_grad_balance_reset_on_restart` | 0 `*place.timing_grad_balance_reset_on_restart` | inflation/GP restart 后是否重新初始化 timing balance 权重；1 表示重新初始化，0 表示保留当前权重 |
| `timing_aggregation_mode` | `smooth` `*place.timing_aggregation_mode` | AAT/RAT 传播聚合方式：`hard` 或 `smooth`（LSE） |
| `timing_aggregation_tau_ps` | 2.0 `*place.timing_aggregation_tau_ps` | `smooth` 模式的正平滑温度，单位 ps |
| `timing_metric_scope` | `setup_plus_recovery` `*place.timing_metric_scope` | placement WNS/TNS 的 max timing check：`setup_only` 或 `setup_plus_recovery` |
| `num_bins_x/y` | 256/256 | 密度网格划分数 |
| `global_place_stages[]` | 见下 | 多阶段全局布局表（可多段） |
| `global_place_stages[].iteration` | 3000 | 本阶段迭代上限，收敛时可提前停止 |
| `global_place_stages[].learning_rate` | 0.01 | 学习率 |
| `global_place_stages[].learning_rate_decay` | 1.0 | 学习率衰减 |
| `global_place_stages[].wirelength` | `weighted_average` | 线长模型 |
| `global_place_stages[].optimizer` | `nesterov` | 优化器 |
| `global_place_stages[].Llambda_density_weight_iteration` / `Lsub_iteration` | 1 / 1 | 密度权重自适应步长 |
| `RePlAce_ref_hpwl` | 350000 | RePlAce 参考线长（能量归一） |
| `RePlAce_LOWER_PCOF` / `UPPER_PCOF` | 0.95 / 1.05 | RePlAce 能量系数上下界 |
| `RePlAce_skip_energy_flag` | 0 | 跳过能量计算 |
| `gamma` | 4 | 抛物线线长平滑系数 |
| `gp_noise_ratio` | 0.0 | 初始布局扰动比例 |
| `random_center_init_flag` / `init_loc_perc_x/y` | 1 / 0.5 / 0.5 | 初始布局放中心及比例 |
| `auto_adjust_bins` | 1 | 自动调整网格数 |

### 绕线拥塞（routability）

| 参数 | 默认 | 含义 |
|---|---|---|
| `route_num_bins_x/y` | 512/512 | 拥塞评估网格 |
| `node_area_adjust_overflow` | 0.15 | 面积调整触发溢出阈值 |
| `two_stage_density_scaler` | 1000 | 两阶段密度缩放因子 |
| `max_num_area_adjust` | 5 | 最大面积调整轮数 |
| `adjust_gpugr_area_flag` | 1 | 使用 GGR 拥塞图指导面积膨胀 |
| `adjust_nctugr_area_flag` / `adjust_rudy_area_flag` / `adjust_pin_area_flag` | 0 / 0 / 0 | 旧 ECC/iRT EGR 兼容路径 / RUDY / 引脚面积调整 |
| `gpugr_backend` | `auto` | 设备和扩展均支持 CUDA 时使用 CUDA，否则使用并行 CPU `cpu_pr_mt`，线程数由 `num_threads` 控制 |
| `gpugr_area_adjust_rrr_iters` | 0 | inflation 只运行 pattern routing，CPU 后端要求为 0 |
| `gpugr_area_adjust_congestion_mode` | `max_hv` | 水平和垂直 overflow 按最大值聚合 |
| `l_shape_routability_flag` / `l_shape_update_interval` | 1 / 30 | 启用 L-shape 目标 / 拓扑与方向更新间隔 |
| `l_shape_weight_max_multiplier` | 10.0 `*place.l_shape_weight_max_multiplier` | 自适应 L-shape 权重在每个校准周期内最多增长到首次校准权重的该倍数；0 表示关闭相对上限 |
| `area_adjust_stop_ratio` / `route_area_adjust_stop_ratio` / `pin_area_adjust_stop_ratio` | 0.01 / 0.01 / 0.05 | 各类面积调整停止比例 |
| `unit_horizontal_capacity` / `unit_vertical_capacity` / `unit_pin_capacity` | 1.5625 / 1.45 / 0.058 | 单位绕线/引脚容量 |
| `max_route_opt_adjust_rate` / `route_opt_adjust_exponent` | 2.0 / 2.0 | 绕线面积调整倍率上限/指数 |
| `pin_stretch_ratio` / `max_pin_opt_adjust_rate` | 1.4142 / 1.5 | 引脚拉伸比 / 调整倍率上限 |
| `risa_weights` | 0 | 使用 RISA 拥塞权重 |

GPUGR 默认继承 workspace 的 `bottom_layer`/`top_layer`。placement 步骤上显式设置的
`place.gpugr_bottom_routing_layer`/`place.gpugr_top_routing_layer`（例如写在
`[params.step.placement.place]` 下）优先。其他 DreamPlace 专用选项以按步骤的
`place.*` 参数提供（`ecc param list --step placement`）。

### 单元 padding 与边界

| 参数 | 默认 | 含义 |
|---|---|---|
| `cell_padding_sites` | 1 site `*place.cell_padding_sites` | 单元 X 向 padding（placement site 宽度的倍数） |
| `bndry_padding_x/y` | 0 | 边界 padding |

### 宏单元

| 参数 | 默认 | 含义 |
|---|---|---|
| `macro_halo_x/y` / `macro_pin_halo_x/y` | 0 | 宏/宏引脚 halo |
| `macro_overlap_flag` / `macro_overlap_weight` / `macro_overlap_mult_weight` | 0 / 8e-6 / 1 | 宏重叠处理 |

### 时序驱动

| 参数 | 默认 | 含义 |
|---|---|---|
| `with_sta` / `enable_net_weighting` / `differentiable_timing_obj` | 1 / 0 / 1 | 内嵌 STA / 网络加权 / 可微时序目标 |
| `pin2pin_max/min_weight` / `pin2pin_accumulate_weight` / `pin2pin_weight` / `pin2pin_net_weighting` | 50 / 10 / 0.2 / 0.0005 / 0 | 引脚间时序权重参数 |
| `net_weighting_scheme` | `lilith` | 网络加权方案 |
| `max_net_weight` | `inf` | 网络权重上限 |
| `momentum_decay_factor` / `start_iter` | 0.5 / 0 | 动量衰减 / 起始迭代 |

模板启用了基于 STA 的时序评估（`with_sta=1`、`differentiable_timing_obj=1`、
`timing_eval_flag=1`），但旧版 `timing_opt_flag` 仍为 `0`。时序优化应视为
需要显式启用的能力；请使用上文已审核的 `place.*` 时序参数，不要假设旧开关
控制全部时序行为。

### 运行时与数值

| 参数 | 默认 | 含义 |
|---|---|---|
| `gpu` / `gpu_id` | 0 / 0 | 是否用 GPU 及设备号（CPU 模式为主） |
| `num_threads` | 8 | CPU 线程数 |
| `dtype` | `float32` | 计算精度 |
| `random_seed` | 3000 | 随机种子（复现用） |
| `deterministic_flag` | 1 | 强制确定性运行 |
| `scale_factor` / `shift_factor` | 1.0 / [0,0] | 坐标缩放/平移 |
| `ignore_net_weight` / `ignore_net_degree` | 1 / 100 | 忽略网表权重 / 最大处理网度 |
| `sort_nets_by_degree` | 0 | 按网度排序 |
| `detailed_place_engine` / `detailed_place_command` | `""` | 外部详细布局引擎及命令 |
| `pin_density` | -1 | 默认关闭引脚密度 inflation；设置为 (0, 1) 内的值可启用 |
| `use_bb` | 0 | 使用包围盒线长 |

## 6. timing optimization（Sizer）

Timing optimization 是多阶段子流程：先用 `workspace.pdk.libs` 运行 setup Sizer；若 `sta_ecc.json` 声明了 `MIN` corner，先用 DreamPlace 对 setup 输出做一次时序驱动详细布局（Timing-Driven DP）以收敛线长并保护关键路径，再同时加载主 corner（`-lib`）与 `MIN` corner（`-minlib`）执行双 corner `-hold_only` 修复，最后用几何合法化（`legalize_flag=1`、`detailed_place_flag=0`）消除少量 hold buffer 局部重叠并发布 ECC 产物；若未声明 `MIN` corner，则直接在 setup Sizer 后运行 DreamPlace 时序驱动详细布局并发布产物。`ecc config timing_optimization` 会列出 `db_ecc.json`、`sizer_ecc.json` 和 `dreamplace_ecc.json`。Sizer 配置控制 setup/DRV 和 hold 修复，ECC 为两个阶段生成命令行。

双 corner hold 修复之后的最后一次内部 DreamPlace 合法化保持 `legalize_flag=1`、`detailed_place_flag=0`，以保护已修复的 hold 时序。


`config/sizer_ecc.json` 由 ECC 管理，与 ecc-sizer 仓库的命令行默认值分开。setup/DRV 和 hold 修复分别使用独立的 RC 映射。

| 字段 | 默认值 | 含义 |
|---|---:|---|
| `setup_stage.global_routing_rc` | ICS55 `MAX_125/Cworst` 映射 | 通过 `timing_opt.setup_global_routing_rc` 设置 setup/DRV 的布线层和过孔 RC，单位与 hold 阶段一致。ICS55 使用 125 °C 下的电阻和最小线宽、最小间距下的对衬底电容。空映射沿用 techLEF RC。preplace 忽略此字段。 |
| `hold_stage.hold_margin` | `0.1` ns | FF/MIN hold-only pass 传给 ecc-sizer 的 `-hold_margin` 附加 hold slack margin。只影响该 pass，不是最终多 corner signoff margin。 |
| `hold_stage.rc_mode` | `global_routing` | Hold 寄生模型：`global_routing` 生成完整的分层/via `setRCFile`；`placement` 是显式的 scalar-RC 对照模式。 |
| `hold_stage.global_routing_rc.corner` | `MIN_m40/Cbest` | 分层 RC 映射的来源 corner 标签。 |
| `hold_stage.global_routing_rc.layers` | ICS55 MET1–MET5 映射 | 各布线层的单位线电阻（ohm/um）和电容（pF/um）。默认电容为 ICS55 Cbest 原表值的 0.5 倍。StarRC 表中的 M6/M7 不在 ECC 使用的 ICS55 LEF 中，因此不写入默认 RC 文件。 |
| `hold_stage.global_routing_rc.vias` | ICS55 CT/VIA1–VIA4 映射 | 当前 MET1–MET5 叠层的各 via/cut 电阻（ohm）。CT_NP/CT_PP 使用保守的 30 ohm。 |
| `hold_stage.placement_wire_rc` | ICS55 `MIN_m40/Cbest` scalar 值 | 显式 placement-RC 对照模式，电阻单位为 ohm/um，电容单位为 pF/um。默认电容同样为 Cbest 原表值的 0.5 倍。 |

| 生成文件或选项 | 来源 | 含义 |
|---|---|---|
| `NN_timing_optimization_sizer/script/<design>.env_file` | 存在时取 Sizer 的 `submit/env_base_file`，否则为 `-num_vt 1`；再追加 PDK | Sizer 环境：追加工艺/单元 LEF（`-lef`）、liberty（`-lib`）及 `<sizer-root>/src/sizer_os.tcl`（`-tclFile`） |
| `NN_timing_optimization_sizer/script/<design>.cmd_file` | workspace 步骤 + PDK | Sizer 命令：`-useOpenSTA`、顶层模块、输入 `-def`/`-v`、`-sdc`、可选 `-spef` 及暂存输出路径 |
| `NN_timing_optimization_sizer/script/setup.rc_file` | `setup_stage.global_routing_rc` | 映射非空时，setup 环境通过 `-setRCFile` 加载布线层和过孔的 `set_layer_rc` 命令，命令不带 `-corner`。 |
| `NN_timing_optimization_sizer/script/hold.env_file` / `hold.cmd_file` | `workspace.pdk.libs` + `sta_ecc.json` 中的 `MIN` Liberty | 可选双 corner（`-lib` + `-minlib`）`-hold_only` pass；默认 hold 模式使用 propagated clock 和 GR RC |
| `NN_timing_optimization_sizer/script/hold.rc_file` | `hold_stage.global_routing_rc` | 生成 `-corner min` 限定的 `set_layer_rc`/`set_layer_rc -via` 文件，并通过 `-setRCFile` 在 GR RC 初始化前加载（主 corner 保持 Tech LEF 单位 RC） |
| `config/sizer_ecc.json` | ECC 模板，也可由 `timing_opt.*` 覆盖 | ECC 将 Sizer 控制项分组放在 `setup_stage` 和 `hold_stage` 下 |
| `data/to/sizer_setup.def.gz` / `sizer_setup.v.gz` | setup Sizer + Timing-Driven DP 输出 | hold pass 的输入快照；只有在 hold pass 成功写出产物后才继续最终合法化 |
| `-min_route_layer` / `-max_route_layer` | 设置后取 `route.bottom_layer` / `route.top_layer` | 直接传给 Sizer 的布线层限制 |
| `data/to/sizer.def.gz` / `sizer.v.gz` | Sizer 输出 | 被内部 DreamPlace 消费的暂存产物；最终合法化成功后保存为 Timing optimization 步骤输出 |

双 corner hold pass 同时加载主 corner（`-lib`）与 `sta_ecc.json` 的 `MIN` Liberty 组（`-minlib`），在保护 setup 余量的前提下修复 hold。默认 `global_routing` 模式通过 `-setRCFile` 为 `min` corner 加载分层/via RC 映射（主 corner 保留 Tech LEF 单位 RC），再在配置的布线层范围内执行 GR；`placement` 保留为显式 scalar-RC 对照模式。它不是最终 STA 的多 corner signoff，也不等价于 `MIN/RCbest` SPEF 评估。最终签核仍由 STA 按完整 `sta_ecc.json` 的 corner/SPEF 组合执行。

对于 `ics55-v2`，如果 `pdk.overrides.libs` 中的双电源 IO 库在所选 `MIN` 组里没有同系列模型，ECC 会在主库所在目录查找匹配的 FF 文件，并将其加入 `hold.env_file` 的 `-minlib`。匹配依据是 PDK 文件名中的系列、所选 MIN 标准单元的核心电压和温度，以及主库的 IO 与核心电压比。显式配置的 `path` 和 `min_path` 优先，`min_path` 始终最后加载。如果无法唯一匹配，请在 `sta.liberty` 的对应 MIN 组中指定 IO 库。自动补库只作用于 Sizer hold，最终 STA 仍按 §13 配置。

运行时根目录必须含 `src/sizer_os.tcl`；ECC 从 `CHIPCOMPILER_ECC_SIZER_ROOT`，或从 `PATH` 上的 `Sizer` 二进制逐级向上查找。`ecc doctor` 同时要求此 runtime root 与 Sizer 可执行文件。完整 `rtl2gds` 链需要 Sizer；对新建或 `--overwrite` 的 `rtl2gds` 目标，`ecc run` 环境预检也会检查它，缺失时会在创建 workspace 前以 `env_not_ready` 失败。已有 workspace 或 `--workspace` 重跑不执行该预检，仍可能在 Timing optimization 执行时失败。

## 7. cts（ecc-tools）

配置 `cts_ecc.json`。子阶段：load data → run cts → save data → analysis。

| 参数 | 模板默认 | 示例（gcd） | 含义 |
|---|---|---|---|
| `skew_bound` | `"0.08"` | 0.08 | 允许的时钟偏斜上限（ns） |
| `max_buf_tran` | `"0.5"` | 0.5 | 时钟缓冲最大翻转时间（ns） |
| `root_input_slew` | `"0.0"` | 0.0 | 时钟根节点输入翻转（ns） |
| `max_sink_tran` | `"0.5"` | 0.5 | 时钟叶节点（sink）最大翻转（ns） |
| `max_cap` | `"0.15"` | 0.15 | 缓冲最大负载电容（pF） |
| `max_fanout` | `"32"` | 32 `*cts.max_fanout` | 时钟缓冲最大扇出 |
| `routing_layer` | `[4,5]` | [4,5] | 时钟走线层范围（层序号，MET4–MET5） |
| `buffer_type` | `[]` | PDK → `[BUFX8_9TLVT, BUFX12_9TLVT, BUFX16_9TLVT, BUFX24_9TLVT]` | 可选时钟缓冲单元（驱动强度递增） |

## 8. routing（ecc-tools）

配置 `routing_ecc.json`，`RT` 组即绕线器参数。子阶段：load data → run routing → save data → analysis。

| 参数 | 模板默认 | 示例（gcd） | 含义 |
|---|---|---|---|
| `RT.-bottom_routing_layer` | `""` | MET2 `*route.bottom_layer` | 绕线最低金属层 |
| `RT.-top_routing_layer` | `""` | MET5 `*route.top_layer` | 绕线最高金属层 |
| `RT.-thread_number` | `"50"` | 50 | 布线并行线程数 |
| `RT.-enable_timing` | `"0"` | 0 | 兼容字段。当前 iRT 原生 JSON 接口未接入。 |
| `RT.-output_csv` | `"0"` | 0 | 兼容字段。当前 iRT 原生 JSON 接口未接入。 |
| `RT.-output_inter_result` | `"0"` | 0 | 导出中间结果 |
| `RT.-temp_directory_path` | 每步生成 | `NN_routing_ecc/data/rt` | 布线中间数据目录 |

用 `ecc param show route.RT.-enable_timing --json` 查询当前版本的 `support`。
兼容字段仍可由原有 `param set` 和 `param apply` 记录。[项目调优](project-tuning.md)会排除已知不受支持的候选，预览这类键时返回 `unsupported_native_parameter`。

## 9. drc / lvs（ecc-tools）

- **drc**：`drc_ecc.json` 为空对象 `{}`——检查规则来自 tech LEF 的层定义与规则，无可调参数。
- **lvs**：无配置文件，工具按默认流程比对版图与网表（输入输出经 `db_ecc.json` 链式传递）。
- **antenna_check**：使用与 DRC 相同的布线后版图数据库作为输入。ECC 生成原生 `antenna_check.rpt` 报告并复制为 `NN_antenna_check_ecc/report/antenna_check.rpt`，同时通过 `-step_json` 将 feature 路径传给 ecc-tools；ecc-tools 写出结构化的 `feature/antenna_check.step.json`。该 JSON 使用 `schema_version: 1`，标识步骤为 `antenna_check`，记录 `antenna_check.violation_count` 和诊断计数，并在 `violations` 数组中保存详细违例。ECC 判定步骤成功时，原生报告和结构化 JSON 必须同时存在；signoff checklist 以非阻塞报告项检查规范报告。

原生接口可以这样指定输出路径：

```python
ecc.check_antenna(config_dict={"-step_json": "/path/to/antenna_check.step.json"})
```

```tcl
check_antenna -step_json /path/to/antenna_check.step.json
```

两者的子阶段均为 load data → run DRC/LVS → save data → analysis。

## 10. filler（ecc-tools）

配置 `filler_ecc.json`。子阶段：load data → run filler → save data → analysis。

| 参数 | 默认 | 含义 |
|---|---|---|
| `-min_filler_width` | 1 | 允许填充的最小 filler 宽度（site 数；间隙小于该值不填充） |

## 11. LEC 步骤（kepler-formal）

这些步骤没有经过审核的 JSON schema，也没有 `ecc param` 字段。kepler-formal 是唯一的 LEC 引擎：
`[flow] lec_engine` 只接受 `kepler_formal`（即默认值）。Yosys（`yosys_lec`）与双引擎（`lec_dual`）
已被移除；ledger 记录了其中之一的 workspace 会报 `flow_mismatch`，需要重建（`--overwrite` 或新
workspace）。

| 步骤 | 步骤目录 | 生成的配置 | 报告 |
|---|---|---|---|
| `lec@<step>`、`post_route_lec` | `<NN>_<step>_kepler_formal/` | `data/lec_config.yaml`、`script/run_lec.yaml` | `report/equiv_status.rpt`、`report/run_lec_status.rpt`、`report/miter_log.txt` |

所有 LEC 步骤共用结果契约 `output/<设计>_<步骤>_result.json`：`status` 为 `proven` 或 `incomplete`，并记录 golden 与 gate 文件的路径、SHA-256、大小与报告路径。只有这些身份信息仍与当前文件一致时证明才有效；未证明或过期的结果会使步骤失败。

| 项 | 内容 |
|---|---|
| `lec@synthesis` 输入 | golden 为 Synthesis 读取的 RTL：其 filelist，否则其 RTL 文件；gate 为综合后的网表。kepler-formal 只在时序等价检查中读取 RTL，因此配置为 `format: sv2v`、`verification: sec`，不施加复位序列。RTL 经生成的 `data/rtl.f` 以 `sv_design1_flist` 传入：它像 Synthesis 一样定义 `SYNTHESIS`，并用 `-F` 嵌套 filelist，使其相对路径源文件与 `+incdir+` 相对 filelist 自身目录解析。结果记录读取该 RTL 时读取的每个文件的身份：RTL 文件，或 filelist 及其源文件、include 目录下的文件和其用 `-F` 嵌套的每个 filelist，再加上它们 `` `include `` 的每个文件（包含文件所在目录或任一 include 目录中的每个同名文件，无论前端选中哪一个）。路径按操作系统打开文件的方式解析，跟随符号链接。修改其中任何一个都会使证明失效（stale）；无法确定 RTL 读取的文件时（`-F`、`+incdir+`、`-I`/`--include-directory`/`--isystem` 与 `+define+` 以外的 filelist 选项，如 `-f`、`-v`、`-y` 或 `--libmap`；含环境变量的路径；以宏 `` `include ``），该步骤在运行 kepler-formal 之前失败并指出对应条目。 |
| `post_route_lec` 输入 | golden 优先级：步骤显式覆盖 → `design.golden_netlist` → 综合映射网表 → 原始输入。`filler` 输出网表为 gate（`NN_filler_ecc/output/<设计>_filler.v.gz`）。它位于 `antenna_check` 之后、`rcx` 之前；post-route LEC 是唯一不按 checker 结果继续传递的例外。 |
| 其他 `lec@<step>` 输入 | golden 与 `post_route_lec` 相同；gate 为它所跟步骤的输出网表（可跟在 `pre_floorplan` 到 `routing` 之间的任何步骤之后）。其后的步骤仍读取那一步的输出。网表之间的检查为组合等价检查（`format: verilog`、`verification: lec`）。 |
| 签核 | 当前有效的 `status=proven` 计入签核清单；布线后 LEC 结果进入签核包的 `final/reports/post_route_lec/`。插入的 LEC 结果只留在各自步骤的 checklist 中。 |

`lec@synthesis` 的证据强度：在我们的测试中，kepler-formal 的 SEC 能发现一个小型带寄存器设计的变异，
但把 `gcd` 的三个手工 RTL 变异（其中一个把 16 位 `resp_msg` 输出取反）判为与正确 RTL 的网表等价，
而同样的取反若出现在网表一侧则能被发现。因此该检查通过时，证据强度不如网表之间的检查。

用以下配置检查综合结果与 RTL：

```toml
[flow]
preset = "rtl2gds"
insert_steps = ["lec@synthesis"]
```

`synthesis_lec` preset 只运行 Synthesis 与 `lec@synthesis`。

## 12. rcx（ecc-tools）

ECC 合并工具默认值与 PDK 覆盖生成 `rcx_ecc.json`。原生 iRCX 读取层映射 `mapping_file` 和显式的 `corners` 数组。每项指定名称、温度、工艺文件和电容表。相对输入路径以 PDK 根目录为基准。

| 参数 | 模板默认 | 示例（gcd） | 含义 |
|---|---|---|---|
| `thread_num` | 64 | 64 | 提取并行线程数 |
| `output` | `/rcx_ecc/output` | `NN_rcx_ecc/data` | 提取结果（SPEF）输出目录 |

输出 SPEF 按 `<设计>_<RCcorner>_<温度>C.spef` 命名（如 `gcd_Cworst_125C.spef`），corner 集合与 STA 的 `signoff` 对齐（由 STA 步骤按 sta_ecc.json 校验 SPEF 完整性）。

## 13. sta（ecc-tools）

配置 `sta_ecc.json`，由 `liberty`（corner → liberty 列表）与 `signoff`（签核 corner 组合）两部分构成。Liberty 相对路径及模板沿用的 `/IP/...` 路径在配置刷新时按 PDK 根目录展开；其他绝对路径保持不变，包括 PDK 外部的宏单元库。子阶段：load data → run sta。`STA max paths` 参数（默认 1000）在运行时直接传入引擎，不落此文件。

| 字段 | 示例（gcd@ics55） | 含义 |
|---|---|---|
| `liberty[].corner` | `MAX` / `WCL` / `TYP` / `MIN` / `ML` | 时序 corner 类型（慢/最差低温/典型/快/快高温库组） |
| `liberty[].temperature` | 125 / -40 / 25 / -40 / 125 | 标准单元库组温度（℃），用于选择对应温度的 SPEF，不覆盖 IO 库的表征温度 |
| `liberty[].path` | HVT + LVT + SVT | 该 corner 的 liberty 文件（PDK 相对路径自动展开） |
| `liberty[].rc_corner` | `Cbest`（可选） | 对该 PVT/RC 组合使用此完整库组，优先于不带该字段的 PVT 默认组；同一 PVT 各组温度必须一致 |
| `liberty[].min_path` | `[]`（可选） | 子宏 early/min 模型路径；同名 late/max 模型放在 `path` 中，不重复加载普通标准单元库 |
| `signoff[0]` | MAX 和 WCL × [Cworst, RCworst]，TYP × [TYPICAL]，MIN 和 ML × [Cworst, RCworst, Cbest, RCbest] | `ics55-v2` 默认签核的 13 个 Liberty × RC 组合 |

ICS55 默认检查 13 个签核场景，包含 MAX（SS、1.08 V、125°C）和 WCL（SS、1.08 V、-40°C）
各 2 个，TYP（TT、1.2 V、25°C）1 个，MIN（FF、1.32 V、-40°C）和 ML（FF、1.32 V、125°C）各 4 个。
覆盖 `sta.signoff` 会改变被分析的组合集合，但不改变综合、CTS、Sizer 等前序阶段的用库。

`power_analysis` 对每个签核项各运行一次 iPW：TYP/TYPICAL 项保留 `data/pw` 的标称输出和
`report/power_analysis.rpt`。每个签核项还会发布到 `report/<corner>_<temp>/<rc>/power.rpt` 与
`feature/<corner>_<temp>/<rc>/power_summary.json`。
Harden 导出所有选中的组合，并保留 TYP/TYPICAL 作为默认模型入口。
若覆盖 `sta.signoff` 后不含 TYP/TYPICAL，这两个步骤会失败，
不会静默改用其他 corner；列表顺序不影响默认模型选择。

ics55 的 corner 命名：`Cworst/Cbest`=电容最差/最好，`RCworst/RCbest`=RC 均最差/最好，`TYPICAL`=典型。

使用 3.3 V GPIO 时，需在 `sta.liberty` 的每个库组中加入对应的
`IP/IO/liberty/ic055l_gpio3p3v_cdg_<PVT>_nldm.lib`。MAX 选用 `ss_v1p08_v2p97_125c`，
WCL 选用 `ss_v1p08_v2p97_m40c`，TYP 选用 `tt_v1p20_v3p30_25c`，MIN 选用
`ff_v1p32_v3p63_m40c`，ML 选用 `ff_v1p32_v3p63_125c`。`sta.liberty` 会替换
整份默认列表，各组均需保留对应的标准单元库。

拼片顶层还需把子宏 Liberty 加入 `sta.liberty`，仅设置 `pdk.overrides.libs`
不会自动补入最终 STA。Harden 按 `sta.signoff` 的每个 PVT/RC 组合，以对应
Liberty、约束和 SPEF 导出
`output/timing_models/<PVT>_<temperature>/<RC>/<top>.lib`（max）和 `<top>_min.lib`；
`timing_models/manifest.json` 记录模型及输入来源。原来的
`output/<design>_harden.lib` 仍为 TYP/TYPICAL 模型。

manifest 的 `path` 和 `min_path` 分别记录两份模型。最终 iSTA 按分析类型
选择 max/min 延迟，setup/recovery 检查来自 max，hold/removal 来自 min；
没有 min 覆盖的单元仍共用普通库。只有 max 模型不能代表子宏的 hold 检查完整。
此接口用于最终 STA 和 Harden；暂不向不支持双模型的优化快照传递 `min_path`。
模型交接完整不等于证明宏提取与展平设计完全等价，仍需检查原始约束及路径覆盖。

同一 PVT 的子宏因 RC corner 不同而有不同模型时，为每个 RC 添加带
`rc_corner` 的完整库组。例如以下片段中的 `path` 必须包含该组的全部
标准单元、IO 和宏库，不能只列宏库，也不能把 TYP 宏库重命名后用于 MIN：

```json
{"corner":"MIN", "temperature":-40, "rc_corner":"Cbest",
 "path":["/pdk/ff_std.lib", "/pdk/ff_io.lib", "/core/timing_models/MIN_m40/Cbest/core.lib"],
 "min_path":["/core/timing_models/MIN_m40/Cbest/core_min.lib"]}
```

将完整列表用 `ecc param set sta.liberty '<JSON列表>'` 配置；已有 workspace
需要同时指定 `--workspace`。没有精确 RC 组时，沿用该 PVT 的无 `rc_corner`
默认组；同一 PVT/RC 的重复组会报错，不按列表顺序任选一组。

每个 corner 的报告由 ecc-tools 按路径类型拆分输出（`NN_sta_ecc/report/<lib_corner>_<温度>/<RCcorner>/`）：

| 文件 | 说明 |
|---|---|
| `qor_summary.rpt` | 时序质量摘要 |
| `timing_max_{in2out,in2reg,reg2out,reg2reg}.rpt` | setup 报告（按路径类型：输入到输出/输入到寄存器/寄存器到输出/寄存器到寄存器），**签核要求 4 份齐全** |
| `timing_min_{in2out,in2reg,reg2out,reg2reg}.rpt` | hold 报告（同上拆分，非签核必需） |

功耗由独立的 `power_analysis` iPW 步骤产生，而不是由每个 STA corner
产生。该步骤使用 TYP/TYPICAL 签核项的 Liberty 与 SPEF。其原生输出为
`NN_power_analysis_ecc/data/pw/power_reporter/power.rpt` 和
`NN_power_analysis_ecc/data/pw/power_reporter/instance_power.tsv`；ECC 将该报告原子复制为
`NN_power_analysis_ecc/report/power_analysis.rpt`，并从报告生成
`NN_power_analysis_ecc/feature/power_analysis.step.json` 供 QoR 使用，将数据放在
其 `power_summary` 关键字下。signoff checklist 同时检查该规范报告。
旧的 `NN_power_analysis_ecc/feature/power_summary.json`
保留作兼容回退。step 文件不再生成重复的顶层 `metrics` 对象。报告存在时，
签核包会将其单独收录为 `final/timing/power/power.rpt`。

### 13.5 emir（iEMIR）

`emir_ecc.json` 提供 `technology_file_path`、`ploc_file_path` 和
`supply_ground_nets`。请显式指定与当前 PDK 和工艺角匹配的工艺文件绝对路径。
本次运行包含 `emir` 时，路径为空、文件不存在或仍指向旧版自动生成的
`config/ics55_synthetic.tech`，ECC 都会在启动工具前报错。
仅创建工作区或运行不含 `emir` 的步骤时可以留空。

```bash
ecc param list --step emir
ecc param set emir.technology_file_path /path/to/process.tech
ecc param set emir.technology_file_path /path/to/process.tech --workspace NAME
# 从 floorplan 之后开始的新流程，需要显式提供对应的 PLOC。
ecc param set emir.ploc_file_path /path/to/power.ploc --workspace NAME
# 仅在核实本设计的电源方案后，填写相应的 DEF 电源/地网络配对：
ecc param set emir.supply_ground_nets '{"VDD":"VSS","VDDIO":"VSSIO"}' --workspace NAME
```

iEMIR 读取前序流程产生的已布线数据库、post-floorplan 的 PDN 位置文件
（`NN_post_floorplan_ecc/output/power.ploc`）以及 `power_analysis`
生成的逐实例功耗。对于带 IO 环的设计，iEMIR 直接基于 LEF PG 引脚几何与 DEF
连接关系建立 IO 环等效电阻网络，不依赖 GDS。`ploc_file_path` 留空时沿用上述上游查找；非空时优先使用
指定文件，可将原 floorplan 的 PLOC 接入单独创建的续跑 workspace。请使用
EMIR 输出目录之外的绝对路径；ECC 原样传递，不复制或重新生成文件，PLOC
必须与输入电源网格匹配。只修改项目参数不会更新已有 workspace，需要指定
`--workspace NAME`，然后执行 `ecc run --workspace NAME --only emir`。

`supply_ground_nets` 默认 `{}`，按 DEF 电源/地**网络名**补齐 Liberty 未指定的返回地，
不会覆盖已知的 Liberty 配对，也不改变电压、功耗或 DEF 连接，并自动排除衬底井引脚等非金属地脚。
非零分电源电流没有明确返回地时会报错。iPW 的原生 V2 TSV 保留每个电源
的电压和功耗，ECC 原样传递。iEMIR 通过
`NN_emir_ecc/report/supply_coverage.rpt` 与 `supply_gaps.tsv` 记录各电源/地是否具有
已分析的图接点。PLOC 未覆盖全部电源域时，即使探索模式执行成功也不代表全芯片电源签核通过。

子阶段为 load data → run EMIR → save data。原生报告位于
`NN_emir_ecc/data/emir/emir_reporter/`，并会复制到 `NN_emir_ecc/report/`。
`emir` 是 advisory 步骤：分析未完成会被记录，但不会单独阻断后续流程。

## 14. harden（ecc-tools）

无专属配置文件：复用 `db_ecc.json` 定位输入（`filler` 输出的 DEF/网表）与输出（`NN_harden_ecc/output`）。子阶段仅 load data → run harden。除 `<设计>_harden.gds` 和 `<设计>_harden.lef` 外，Harden 还在 `output/timing_models/` 下为每个已配置的签核场景导出 max 和 min Liberty 模型。默认的 `<设计>_harden.lib` 仍为 TYP/TYPICAL 的 max 模型（见 §13）。

Harden 不生成 DEF。其可选布局视图可复用上游快照。若无可复用的快照，`eager` 模式或正在录制 Replay 时会立即导出视图；`lazy` 模式下未录制 Replay 时则不提供该视图。`flow.skip_display_plots=true` 会跳过缩略图生成和复制。

## 15. 各步骤的 ECC CLI 配置命令

所有字段的设置方式相同——`ecc param set KEY VALUE`——因此每个步骤只给出少量代表性示例；执行列出的 `ecc param list --step STEP` 可查看当前版本完整的可调字段、默认值和约束。`VALUE` 是待替换的值占位符；列表和对象必须传入 JSON 字面量，例如 `ecc param set cts.routing_layer '[4, 5]'`。命令默认写入项目的 `ecc.toml`；要修改已创建的 workspace，请在命令末尾追加 `--workspace NAME`（PDK 路径参数除外，见 §1.4）。

### 15.1 公共 db 配置与 PDK 路径

`db_ecc.json` 的 DEF、网表、输出目录等路径由步骤调度生成，不能通过 CLI 设置。下列 PDK/设计资源路径会写入相应的 db 字段：

```bash
ecc param list --all --plain   # pdk 是配置 owner 而非 flow 步骤：--step pdk 列不出内容
ecc param show pdk.tech
ecc param set pdk.tech VALUE   # pdk.lefs、pdk.libs、pdk.gds、pdk.mapping_file、pdk.sdc、pdk.spef 用法相同
```

`pdk.root` 使用 `ecc pdk set-root PATH`，不属于 `ecc param`。绕线首层由 routing 步骤的 `route.bottom_layer` 设置，见 §15.6。

### 15.2 synthesis

除目标频率和可选 `read_slang` 额外参数外，`global_var.tcl` 的输入、输出和 PDK 派生变量均不提供逐字段 CLI 覆盖：

```bash
ecc param list --step synthesis
ecc param set design.frequency_mhz VALUE
ecc param set synthesis.slang_args '["--allow-hierarchical-const"]'
```

### 15.3 floorplan

`temp_directory_path` 为流程生成/保护路径，不能通过 CLI 设置；其余已审核的 `floorplan_ecc.json` 字段用法相同，例如：

```bash
ecc param list --step pre_floorplan
ecc param set floorplan.core_util VALUE
ecc param set floorplan.die_builder.die_size.width_micron VALUE   # 嵌套字段使用点路径
ecc param set floorplan.phy_placer.well_tap.distance_micron VALUE
```

### 15.4 placement / legalization

每个 DreamPlace 步骤解析出自己的 `<step dir>/config/dreamplace_ecc.json`，因此 `place.*` 按步骤设置（§1.6）。`aux_input`、LEF/DEF/网表输入、结果目录和设计名由流程管理，不提供 CLI 参数。

```bash
ecc param list --step placement
ecc param set placement:place.target_density VALUE
ecc param set placement:place.num_threads VALUE
```

legalization 使用自己的 `legalization.*` 参数：它们与对应的 `place.*` 参数写同一个 DreamPlace 字段，但只写入 legalization 的步骤配置；未设置时读取步骤自身默认值（如 `single_side_cell_padding_flag=1`）或 workspace 基线值。强制项（`run_modes.MODE_FLAGS`）最后生效；`detailed_place_flag` 保持关闭以保护已修复的 hold 时序，不可设置。

| 参数 | 类型 / 范围 | 默认值 | 写入（配置字段） |
|---|---|---|---|
| `legalization.cell_padding_sites` | int [0, 64]（site 数） | 1（sg13g2：0） | dreamplace `cell_padding_sites` |
| `legalization.single_side_cell_padding_flag` | {0, 1} | 1 | dreamplace `single_side_cell_padding_flag` |
| `legalization.bndry_padding_x` | int ≥ 0（dbu） | 0 | dreamplace `bndry_padding_x` |
| `legalization.bndry_padding_y` | int ≥ 0（dbu） | 0 | dreamplace `bndry_padding_y` |
| `legalization.num_threads` | int ≥ 1 | 8 | dreamplace `num_threads` |
| `legalization.deterministic_flag` | {0, 1} | 1 | dreamplace `deterministic_flag` |

```bash
ecc param set legalization:legalization.cell_padding_sites 0
ecc run --set legalization:legalization.num_threads=4
```

这些取值不作用于 timing_optimization 的内部合法化。

### 15.5 timing optimization

Sizer 的 FF/MIN hold-only pass 使用 ECC 自己维护的配置。其内部 DreamPlace 合法化由 workspace 基线（§1.6）解析出自己的 `<step dir>/config/dreamplace_ecc.json`（`cell_padding_sites` 默认置为 `0`），没有可设置的 DreamPlace 参数；布线层限制使用 §15.6 的 `route.bottom_layer` / `route.top_layer`；Sizer 的输入、输出和生成脚本仍由流程管理。

```bash
ecc param list --step timing_optimization
ecc param set timing_opt.hold_margin VALUE
ecc param set timing_opt.hold_rc_mode global_routing
```

`timing_opt.hold_margin` 映射到 `sizer_ecc.json` 的 `hold_stage.hold_margin`，单位是 ns，默认值为 `0.1`，并会以 `-hold_margin VALUE` 写入生成的 `hold.cmd_file`。`timing_opt.hold_rc_mode` 选择 `hold_stage` RC 模式；`global_routing` 还会生成 `hold.rc_file` 并写入 `-setRCFile`。


### 15.6 cts 与 routing

```bash
ecc param list --step cts
ecc param set cts.max_fanout VALUE
ecc param set cts.skew_bound VALUE
ecc param set cts.routing_layer VALUE
ecc param set cts.buffer_type VALUE

ecc param list --step routing
ecc param set route.bottom_layer VALUE
ecc param set route.top_layer VALUE
ecc param set route.RT.-thread_number VALUE
```

`routing_ecc.json` 的临时目录由步骤调度生成，不能通过 CLI 设置。

### 15.7 插入的 LEC 检查、drc、lvs、post_route_lec 与 power_analysis

这些步骤没有可由 `ecc param` 修改的步骤配置：`drc_ecc.json` 为空，LEC 步骤使用自行生成的 kepler-formal 配置（见 §11），LVS 走工具默认流程，`power_analysis` 没有显式步骤配置（运行器内部复用 `db_ecc.json`）。可用下列命令确认实际配置文件：

```bash
ecc config lec@synthesis   # 插入的 LEC 检查，按其步骤名
ecc config drc
ecc config lvs
ecc config post_route_lec
ecc config power_analysis
```

### 15.8 filler

```bash
ecc param list --step filler
ecc param set filler.-min_filler_width VALUE
```

### 15.9 rcx

`output` 是流程生成路径；可调运行参数为：

```bash
ecc param list --step rcx
ecc param set rcx.thread_num VALUE
```

### 15.10 sta

`liberty` 默认取 PDK 提供的 corner 列表，一般无需改动；确需修改时可通过
`ecc param set sta.liberty` 传 JSON 字面量（corner/temperature/path 条目）。
STA JSON 的签核 corner 和运行时最大路径数可配置：

```bash
ecc param list --step sta
ecc param set sta.signoff VALUE
ecc param set sta.max_paths VALUE
```

### 15.11 harden

harden 没有专属 `ecc param` schema；它只复用流程生成的 `db_ecc.json` 输入输出。使用 `ecc config harden` 可确认该步骤没有配置文件。

### 15.12 emir

新建工作区前设置项目参数。修改已有工作区时加上 `--workspace NAME`。

```bash
ecc param list --step emir
ecc param set emir.technology_file_path /path/to/process.tech
ecc param set emir.technology_file_path /path/to/process.tech --workspace NAME
```

包含 `emir` 的运行必须配置工艺文件。分析结果仍作为参考，详见 §13.5。

## 16. 配置查看与修改速查

```bash
ecc config pre_floorplan     # 看 floorplan 各阶段实际用的配置文件列表
ecc config --plain            # 项目级配置（ecc.toml 解析后）
ecc param list --step cts                 # 查看 CTS 全部可调字段
ecc param list --all                      # 查看完整审核 schema（--all --plain 同时列出 pdk.*）
ecc param apply --set k=v --unset k2      # 原子批量应用参数修改
ecc param show KEY / diff                 # 单参数 / 与默认差异
ecc param set placement:place.target_density 0.55  # 改按步骤参数（写入 ecc.toml，下次新建 workspace 时生效）
ecc param set cts.skew_bound 0.05         # 直配 CTS JSON 字段
ecc param unset placement:place.target_density     # 移除覆盖，恢复默认值
ecc param set cts.skew_bound 0.06 --workspace default  # 只改指定 workspace（见 §1.4）
ecc param diff --workspace default        # 该 workspace 的局部覆盖及 baseline
ecc run --set placement:place.target_density=0.55  # 一次性覆盖：仅新建（含 --overwrite）workspace 时生效
```

修改层级建议：**参数统一走 `ecc param`（宏摆放走 `ecc macro`）；用 `--step` / `--all` 发现字段；不要直接改 `params.toml` 或 `config/` 下的受管文件**。步骤配置派生会覆盖映射字段；完整的 `ecc workspace refresh` 在检测到修改时会拒绝执行，除非显式传入 `--force`。

---

*`*` 标记表示该字段由用户参数驱动。*

## 17. 自动化配置边界

本节面向自动化代理（agent）和批量脚本，约束配置参数时的操作边界。

调参之前，先用 `ecc param list --all`、`ecc param show` 或当前版本的 `--help` 确认哪些字段是公开的，再按字段所属的 scope 用 `ecc param set` / `ecc param unset` 修改。一般不要直接编辑 `home/params.toml`、生成的 JSON/Tcl 或内部模板。用公开参数 `qor.profile` 和 `qor.power_budget_w`（瓦）调整 [QoR 评分](ecc-qor-ref.cn.md)，两者仅影响分析。`run --set` 只对新 workspace 生效，并且要记录到候选实验的来源信息（provenance）里；在已有 workspace 上改参数时，先确认哪些步骤会失效、需要重跑哪些范围。

文档里提到、但当前公开 schema 中没有的字段，不等于可以直接使用的接口。流程策略应通过项目 `ecc.toml` 的 `[flow]` 键配置（`preset`、可选的 `start`/`end`、`skip_steps`、`lec_engine`、`insert_steps`、`max_parallel_steps`），不要手改已持久化的 workspace `home/params.toml` 或 `home/flow.json`；同样不要手写 QoR profile/预算或未经审核的 DreamPlace 字段。如果遇到能力缺口（capability gap），如实记录版本、命令输出和影响即可，不要假装配置成功。修改 frequency、corner、约束或验证覆盖都会改变实验的语义：这类实验要建独立候选，不能和原始结果直接对比。
