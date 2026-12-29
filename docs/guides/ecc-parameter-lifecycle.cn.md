# ECC 参数生命周期

本文面向 ECC 维护者和集成方，是描述 workspace 行为的语义契约。本文
说明参数值如何从声明流向运行中的步骤，以及沿途有哪些机制保护持久化
状态。本文不是用户命令参考；命令和文件字段请参阅
[CLI 配置参考](ecc-config-ref.cn.md) 和
[CLI 用户指南](ecc-user-guide.cn.md)。

## 优先级矩阵

**新建（fresh）** workspace 时（`ecc run`、`ecc workspace refresh`），
每个 key 按以下优先级取最高层生效：

| 层 | 来源 | 生效范围 |
| --- | --- | --- |
| 1 | `ecc run --set key=value`（可重复） | 仅新建 run |
| 2 | `ecc.toml` `[params.*]` | 仅新建 run |
| 3 | `ecc.toml` `[design] frequency_mhz` | 显式设计频率 |
| 4 | `project.json` `base_design.frequency_mhz`（仅设计时钟频率；manifest 不再携带其它参数） | manifest 工程 |
| 5 | schema 默认值（`chipcompiler/data/config_params/`、legacy 注册表模板） | 始终 |

外部时序文件中的主时钟声明决定生成约束时使用的时钟。该声明优先时，ECC 会提示被覆盖的时钟设置。

manifest 基础层是"地板"而不是"覆盖"：`ecc.toml` 与 `--set` 的值叠加在
它之上，因此已声明的 base 值只输给更高层、只赢过 schema 默认。早于
`frequency_mhz` 的旧 manifest 仍通过其 `base_design.parameters.frequency_max`
读取频率；可调参数不再从 `project.json` 读取，只在 `ecc.toml` 或各 workspace
的 `params.toml` 中设置。

**已有（existing）** workspace 复用其持久化的 `home/params.toml`，
不再重新解析上述矩阵：

- `--set` 直接被拒（`set_requires_fresh_run`）；
- `ecc.toml` `[params]` 被忽略，并给出 `params_ignored_on_existing_run`
  警告，仅对 `ecc.toml` 值与 workspace 当前值不同的参数披露
  `ecc param set --workspace` 修复命令；
- 修改应走 `ecc param set/unset --workspace NAME`：它编辑
  `home/params.toml` 并刷新派生的 `config/*.json`。

`skip_steps` 遵循同一收敛方向：显式的 `ecc.toml` `[flow] skip_steps`
（含空列表 `[]`）优先于 `project.json` workspace 条目，后者优先于代码
默认 `("diff_opt",)`；设为 `[]` 可开启 `diff_opt`。
两个面声明的策略不一致时，`ecc run`/`ecc check`
发出 `skip_steps_shadowed` 警告并指明获胜来源。

## 生效时机

- **新建 run / refresh**：参数在创建时固化进 workspace——写入
  `home/params.toml`，并由此（连同 PDK）派生 `config/*.json`。
  此后 CLI 不在派生路径之外重写这些配置。
- **已有 run**：持久化的 `home/params.toml` 是权威。直接重跑默认保留
  用户参数（`flow.run` / `prepare_workspace_for_rerun(preserve_user_inputs=True)`）：
  被重跑的步骤按当前参数重新生成配置输入，下游步骤标记为未开始。
- **GUI 运行**：`workspace.open` 本身不做配置刷新。派生配置在两条时机刷新：通过 GUI 保存参数时（`workspace.step_configuration.update` / `workspace.configuration.update`），以及运行前 flow 中存在 stale 步骤时。因此同一 `home/params.toml` 下 GUI 会话与 CLI 会话收敛到同一套 `config/*.json`。

## 步骤参数的记录位置

Workspace Spec 只描述结构（设计、输入、PDK、flow），不再携带参数。新建
workspace 从 PDK 模板与 schema 默认值起步，之后通过 `ecc param set --workspace`
或 `apply_workspace_parameters` 设置参数。经 `update_workspace_from_spec`
重建 workspace 时，已存储的参数、直接 config 补丁、按步骤取值和基线 journal
会被带入新 workspace；带入的值会按新 PDK 家族重新校验。

`macro_placement` 由 `ecc` 执行（插入 `lec@synthesis` 时目录为 `04_macro_placement_ecc/`）。
默认的 `macro.engine = "ifp"` 使用原生 C++ iFP，在 CPU 上进行考虑设计规则（DRC）的解析式摆放，
无需 GPU 或 DreamPlace。通过 `ecc macro`、Chip Viewer 或 `ecc.toml` 设置的 `macro.placements`
列表非空时，ECC 跳过两种自动引擎。刷新配置时，ECC 将坐标写入 `config/macro_location.tcl`，
`post_floorplan` 使用配置的 halo 和阻挡设置。

DreamPlace 参数按步骤记录。仅当 `macro.engine = "dreamplace"` 且自动摆放宏时，
宏摆放步骤才会生成自己的 DreamPlace 配置。工作区的 `config/dreamplace_ecc.json` 是基线。
placement、diff_opt、diff_sizing、legalization 以及
timing_optimization 的内部合法化，各自由基线加 `[params.step_params.<step>]`
中该步骤的取值解析出 `<step dir>/config/dreamplace_ecc.json`。DreamPlace 参数
总是带步骤设置（`<step>:<param>` 键、`param apply` 的 `--step`、`ecc.toml` 的
`[params.step.<step>]`），只能设置在 schema 声明的步骤上，修改只从该步骤开始失效。
步骤不在 workspace 的 flow 中报 `unknown_flow_step`，
不带步骤的键报 `parameter_step_required`，参数未声明的步骤报
`parameter_not_applicable`。workspace 级（非按步骤）参数从读取其任一目标配置的最早
flow 步骤开始失效，而不只是从其声明的步骤开始：`route.bottom_layer` 还会写入 floorplan
的 db 配置（从 pre_floorplan 开始）。在完整流程中，iFP 读取 `route.top_layer` 来设置宏保护，
因此修改该参数会从 `macro_placement` 开始失效。

每个步骤目录在 `req.json`/`rsp.json` 旁还有 `params.json`，由步骤 worker 在
工具确定最终 config 之后写入。它列出适用于该步骤的每个参数的 `value`、
`default` 与 `source`（`default`、`ecc.toml`、`cli`、`project.json` 或
`workspace`），以及这些参数当前在工具 config 中的取值（按 config 文件与 JSON
路径索引）；DreamPlace 参数报告该步骤自己的取值与 config。[项目调优](project-tuning.md)只读核对这些步骤输入记录。
运行流程仍从受管配置读取参数。每个显式
参数创建时所属的层记录在 `home/params.toml` 的 `[params._param_sources]` 下。

`ecc config --workspace <id>` 同时展示项目输入和 workspace 的当前参数值。
步骤参数使用 `<step>:<param>` 键，与 `ecc param show` 一致。创建时的 `--set`
记录若与当前值不同，会标记为 `cli (create-time)`，不会覆盖当前值。
此查询只读，不会向 `project.json` 写入参数补丁。

## CLI 与 GUI 差异

| 关注点 | CLI（`ecc`） | GUI（ECOS Studio） |
| --- | --- | --- |
| spec-mode workspace 的参数意图 | `home/params.toml` | `engineering-snapshot.json` 的 `workspaceSpec` |
| 快照版本号 | 显式 `--workspace` 运行路径不感知 | `workspaceRevision` 乐观并发 |
| 漂移检测 | `params.toml` 新于快照时给出 `workspace_spec_drift` 警告 | 快照校验（Studio 侧） |
| 覆盖手工编辑的 `config/*.json` | `ecc workspace refresh` 以 `derived_configs_modified` 拒绝（列出文件），除非 `--force` | 派生刷新会记录 hash 清单（`home/config-derived-manifest.json`） |
| manifest 状态写回失败 | `manifest_write_back_failed` 错误记录并附修复命令；run 结果不受影响 | n/a |

漂移与 refresh 防护刻意做成单向绊线，而非双向同步：触发时优先使用
`ecc param set --workspace`（或改 `ecc.toml` 后 refresh），而不是手工
编辑生成文件。

## schema 版本化

只支持当前 workspace 格式；旧文件不再迁移，请用当前 ECC 重建 workspace。

| 文件 | 字段 | 必需版本 |
| --- | --- | --- |
| `home/params.toml` | `schema_version` | 4 |
| `home/flow.json` | `schema_version` | 3 |
| `home/engineering-snapshot.json` | `schemaVersion` | 7 |

`chipcompiler/data/schema_versions.py` 在加载前检查声明版本。旧版本会提示重建
workspace，更新版本则 fail-closed，不会继续解析。非法快照抛出
`EngineeringSnapshotError`，不支持的版本报告 `snapshot_rebuild_required`。

## Engineering Snapshot 载荷边界

`home/engineering-snapshot.json` 是有界投影，不是完整 EDA 报告的容器。
`collect_workspace_projections()` 构建纯 artifact 索引——只含身份与可用性，
payload 正文与内容哈希绝不进入快照（ADR-0010）——以及有界 top-N 预览：

| 边界 | 上限 | 超限行为 |
| --- | ---: | --- |
| artifact 索引条目数 | 4096 | 快照构建以 `EngineeringSnapshotError` 失败；不写入新文件 |
| Signoff checklist 源文件正文 | 1 MiB | checklist 与 signoff 投影退化为空 / unavailable |
| Signoff checklist 投影条目数 | 512 | 快照构建以 `EngineeringSnapshotError` 失败；不写入新文件 |
| 序列化后的 Engineering Snapshot | 16 MiB | 写入以 `EngineeringSnapshotError` 失败；原子写保证旧文件不变 |
| timing / hotspot 预览条目 | 各 5 条 | 截断，并置 `issuesTruncated` / `hotspotsTruncated` |

索引绝不内联报告正文：Studio 沿 artifact 的 workspace 相对 `reference`
按需读取并校验文件。不得为了容纳报告而提高 Studio 读取上限；完整报告
保持为 artifact，其正文不进入快照。

STA corner 明细的发现不依赖聚合文件 `sta_timing_issues.json` 的投影。ECC
按确定性顺序索引最多 32 组 `feature/<process>/<rc>/qor_summary.json` 和
`timing_paths.json`，并记录为可校验 artifact。Studio 通过 artifact ID
按需读取并校验用户选中的单个 corner；真实文件引用和报告正文不会进入
renderer 可见的快照投影。

### STA corner 最大并行数

Studio 创建 Workspace 时，Flow Setup 可设置 `sta.max_parallel_corners`，
可选范围为 1 到有效 signoff corner 组合数，ECC 默认值为 5。组合数来自 ECC 参数目录和
项目预设，`ics55-v2` 默认 13 个组合。Studio 遵循运行时参数目录声明的上限。
ECC CLI 接受正整数，实际调度上限受生成 STA JSON 的 signoff 组合数约束，
signoff 缩减时不会启动多余 worker。它是 STA 直配参数：经过 ECC CLI 参数校验后，
覆盖记录写入 `home/params.toml`，配置刷新将其重放到 STA JSON 的
`max_parallel_corners`，不得由 GUI 直接写生成配置。

```bash
ecc param set sta.max_parallel_corners 3 --project /path/to/project --workspace baseline
ecc param show sta.max_parallel_corners --project /path/to/project --workspace baseline
```

ECC 工具层从生成配置读取上限，不再使用 `ECOS_AGENT_STA_WORKERS`。
GUI 的 CLI flow、独立 ECC CLI 和 Agent flow 共用同一调度实现。
Linux 实际并行数还受 CPU 数量和内存余量约束，非 Linux 为串行。
新增 worker 前检查 `MemAvailable` 与 cgroup v2 的 `memory.max/current`，
保留至少 1 GiB 或有效容量的 10%（取较大值）。单 worker 内存估算至少
1 GiB、启动时父进程 RSS 的两倍，并随已运行 worker RSS 的 1.5 倍上调。
余量不足或无法读取时不再增加 worker；无活动任务时仍允许一个 corner
运行，以避免调度死锁。该估算不是内存保证，单 corner 仍可能耗尽内存。
所有 corner 成功后才发布结果，失败或取消仍回收 worker 并清理输出。
STA 峰值内存统计包含同时运行的 corner 子进程。
