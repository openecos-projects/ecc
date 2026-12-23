# 用项目历史分析芯片质量

`ecc report quality` 读取项目中已提交的步骤和证据，按需汇总。CLI、ECOS Studio 和 ECC Web 使用同一份 ECC 分析结果。分析无需启动 EDA、同步 PDK、刷新配置或重建工程快照，默认对项目和工作区均为只读。原有 `ecc report project`、运行和导出流程保持各自的语义。

## 先看一次运行

在已登记的 workspace 目录中执行 `ecc report quality`，也可在任意目录明确指定项目和 workspace ID。

```bash
ecc report quality --project "$PROJECT" --workspace "$WORKSPACE"
ecc report quality --project "$PROJECT" --workspace "$WORKSPACE" --json
```

项目目录含 `project.json`。从项目目录调用时，若只有一个符合条件的工作区，可省略 ID。工作区须为项目下以唯一登记 ID 命名的直接子目录，排除已归档项、符号链接和外部工作区。报告包含本次请求范围、执行结果、质量门禁、证据、交付和筛选资格。结束于 STA 或 EMIR 的试验可正常完成，完整交付仍为 `not_requested`。门禁阻断和工具异常分列。已确认的阻断优先保留，未执行步骤产生的依赖缺件不重复归因。

- 先查 `findings` 和 `issues` 中的步骤、来源、实测值、比较符、门槛和核查动作。参数目录只提供核查入口。缺少作用证据时不要直接改值。
- `timing` 分开显示 Setup、Hold 的最差余量、TNS、违例端点数及对应角。原始 `sta_setup_wns` 和 `sta_hold_wns` 沿用有符号最差余量的定义。最差角可能不同。报告的负零仍可能伴随真实违例。对照时只有身份可核对的同角路径才配对。
- `evidence` 包含阶段变化、物理验证、功耗和 EMIR。优先核对结构化总数、单位与覆盖范围。抽样路径、预览标记、缺失活动信息、合成电源模型均有局限。只有相同版图坐标系和来源可核对时才联查热点。
- `parameters.records` 区分默认、项目、创建时、当前、已执行步骤记录和工具配置值。修改后的参数尚未重跑时，当前设置可能不同于上次实际设置。

## 读懂终端中的实测值

默认输出和 `--plain` 使用相同的文本格式。`Measured` 先列目标和约束中的指标，再补充可用的 setup/hold 最差余量、功耗、填充前标准单元面积、裸片面积、综合面积、DRC 和 LVS 数量。`-` 表示缺测。`Current minus` 下只列可计算的非零差值及趋势，完整记录见 `--json` 的 `[0].quality.comparison`。`--plain` 与 `--json` 互斥。

| 指标 | 来源与用途 |
|---|---|
| `active_std_cell_area` | 取 placement、CTS、timing_optimization、routing 中最后有效的 `std_cell_area`（`um^2`），可作为最小化目标。填充与后续签核不会覆盖它。比较时要核对来源步骤与范围。 |
| `active_std_cell_count` | 同一组填充前步骤的 `std_cell_count`，仅用于观察趋势。 |
| `sizer_added_instances`、`sizer_removed_instances`、`sizer_changed_masters` | Sizer 在 timing_optimization 阶段新增、移除实例及更换单元类型的次数，仅用于观察趋势。可结合面积变化核对尺寸调整的影响。 |
| `power_analysis_computed_total_uw` | 功耗分析记录的动态与漏电功耗之和（`uW`）。综合估计和工具显示的舍入总值不能代替这条测量。 |

## 从一次观测走到下一轮试验

默认参数可用于建立起点。建议先明确目标与不能牺牲的指标。以下数值仅演示输入语法。选择本设计可用的参数、单位和指标，以 `comparison.catalog` 和 `parameters.records` 为准。

```bash
ecc report quality --project "$PROJECT" --workspace "$WORKSPACE" \
  --compare "$BASELINE" --objective sta_setup_wns --objective die_area \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.08,"unit":"ns"}' \
  --set timing_opt.hold_margin=0.05 --json
```

1. `--compare` 指向同一项目的另一条记录。差值方向为当前减基线。用户约束的余量为距满足边界的距离，负值表示违反约束。只有允许优化方向的注册指标可作目标，最多三个。约束最多十六条，支持 `>=` 与 `<=`，要求原生单位。
2. `comparison.points` 保留可比性、原因、目标实测结果和约束余量。对设计、冻结输入、时钟约束、工艺、模型、角、流程、工具、测量方法、活动及种子逐项核查。确认不同的条件分开处理，关键信息缺失时限制比较。不同分析口径的指标禁止求差。复用同一代次不会增加独立样本数。
3. 在相同证据等级内看 Pareto 前沿。`experiments` 只提供有项目实测支撑的单变量复验方案，列出参考工作区、改善项、牺牲项、重复及反例。`replay` 表示需要核验条件后复现，`verify` 表示可优先单独验证。多参数共同变化只作整体对比。单次样本可查看成本和基线，暂不推导最佳值。没有目标时只列事实，不做目标排序。
4. `--set` 只预览，可重复传入最多十六个不同参数。预览会核查参数范围、作用步骤及多个参数对同一字段的冲突。检查 `parameters.preview.valid`、`errors`、`firstAffected`、`retained`、`affected`、`invalidated` 及 `cost`。不支持直接修改的工艺和路径类设置应通过现有受管入口处理。
5. 用既有项目操作创建独立对照，保持其余条件一致。真实运行完成后重新查询该项目。以实测前后差、重复对照波动、用户约束、全流程签核和交付证据决定是否采纳。质量分析不自动执行、写参数、剪枝、导出或覆盖默认值。

## 如何读资源估算

终端表格按步骤列出当前耗时和峰值 RSS、历史耗时中位数与 RSS 的 P90，各自附样本数。`Reference` 最多展开三个来源 ID，并标出其余数量及失败、排除计数。
有效且有变化的预览在 `Preview only` 下展示受影响步骤、参数前后值与资源汇总。`parameters.preview.cost.estimates` 中有来源的步骤逐行显示秒数、MiB、来源 ID 和 `matched`（匹配目标设置）或 `historical only`（仅历史参考）。`Incomplete estimates` 列出缺测步骤。预览校验失败时显示参数键和错误码。

`history.steps` 的 `currentSeconds` 和 `currentPeakRssMiB` 是当前记录。`elapsedSeconds`、`peakRssMiB` 各自保留样本数、最小值、中位数、线性插值 P90、最大值。`sourceIds` 和 `conditions` 说明来源及限制。完整成功的独立步骤可以提供测量，即使之后的步骤未完成。失败、跨代次和无法核实的样本不计入成功分布。旧记录仅有 runtime 时只提供耗时。

预览根据各步骤实际读取的配置和上游已生效参数匹配。存在相同目标设置时优先使用，否则标为普通项目历史参考。新建分支需核对直接父代入口、产物摘要、输入和上下文，能核验的前缀可作资源参考，PPA 资格另算。只有一次观测时，各分位数等于这一条测量。

- `cost.elapsedSeconds` 累加有记录的各步中位耗时。并行调度、负载或排队都会影响实际墙钟时间。
- `cost.peakRssMiB` 取各步骤可用 P90 中的最大值。采样来自隔离进程树，可能漏掉短峰或重复计算共享页，不能当作并行任务总内存上限。
- `coveredSteps` 要求耗时和内存均有记录。`missingSteps` 报告缺测或仅部分有值的步骤。未知值保留为空，不计为零。

## 项目目录和数据更新

默认检查当前工作区和最多 16 个其他工作区，显式基线及直接来源优先，再参考项目登记时间。`--history-limit` 允许 1 至 64。可在 `history` 查看采样、跳过和截断情况。不会扫描未登记目录或读取任意外部工作区。

```bash
ecc report quality --project "$PROJECT" --workspace "$WORKSPACE" --refresh-index
ecc report quality --project "$PROJECT" --workspace "$WORKSPACE" --clear-index
```

`--refresh-index` 与 `--clear-index` 互斥。本地 CLI 显式刷新时才在 `$PROJECT/analysis/ecc-quality-index.v1.json` 原子替换本次窗口的派生摘要。总大小上限 4 MiB，超限可缩小窗口。摘要含工作区 ID、版本、指标、执行和资源事实及上下文摘要，不复制网表、版图、日志、详细路径、完整配置或建议。清理只移除可识别的 ECC 索引，保留目录和其他文件。原有 workspace 的 `analysis` 工件继续作为来源，无需额外文件。Studio 和 Web 不提供写索引的接口。

每次查询均以现有证据重新计算，索引供核对和外部整理。`history.index` 区分未建立、当前、部分覆盖、过期及损坏。更换 EDA、模型、工艺、输入或指标方法后复查来源。`dataDigest` 标识本次对照数据，`policyDigest` 标识规则、目标和约束。仅调整用户约束不改变原始测量。保留原工作区或归档才可重放历史，索引不承担备份和恢复。

## 接口和错误

成功时 `--json` 返回单元素数组，读取 `[0].quality`，当前 `schemaVersion` 为 1。CLI 的 JSON 记录预算为 4 MiB。方案级校验失败会在有效报告中返回 `preview.valid=false` 和逐项错误。无效请求、证据不可用或读取中途发生变化时，命令返回非零并使用 `QUALITY_INVALID`、`QUALITY_UNAVAILABLE` 或 `QUALITY_STALE`。集成端可用隐藏选项 `--expected-revision` 传入 `workspaceRevision`，拒绝过期预览。查询结束前会复查项目和参与分析的工作区。即使原先缺失的证据在读取期间刚发布，也可能返回 `QUALITY_STALE`。遇到并发更新请重新加载后查询。

Studio 通过受管工作区的 IPC 读取。Web 使用已授权项目的 `POST /api/projects/:projectId/workspaces/:workspaceId/quality`，请求可包含 `compare`、`objectives`、`constraints`、`overrides`、`historyLimit`、`expectedRevision`。空对象可查询当前报告。过期响应为 409。两端都需要实际运行的 ECC 支持 `ecc report quality`。旧版 CLI 的现有功能可继续使用，新质量页会提示升级。

参阅 [质量指标与签核](ecc-qor-ref.cn.md) 和 [PPA 探索](ecc-ppa-dse-guide.cn.md)。
