# 项目调优与 PPA 迭代

[English](project-tuning.en.md) · 离线阅读 `ecc doc tuning --lang cn`

先用一次运行建立 PPA、耗时和内存基线。同一项目有更多运行记录后，再找出只改了一个参数的对照，预览重跑范围和成本，最后用独立运行验证收益。一次观测可以帮助估算成本，无法证明哪个值最优。

`ecc report tuning`、ECOS Studio 和 ECC Web 共用 ECC 的分析结果。默认只读，不启动 EDA、同步 PDK、刷新配置、重建快照或向工作区增加文件。评分和门禁沿用 `ecc report qor`，签核沿用 `ecc signoff`。项目调优只帮助选择下一轮实验。

## 第一步，查看当前运行

在已登记的工作区目录中执行 `ecc report tuning`，或从任意目录指定含 `project.json` 的项目和工作区 ID。

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE"
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --json
```

从项目目录调用时，若只有一个符合条件的工作区，可省略 ID。仅使用项目下以唯一登记 ID 命名的直接子目录，排除已归档项、符号链接和外部工作区。`--json` 的 `[0].quality` 是下文各字段的根对象。

- 先看 `scope` 和 `states`。执行到 STA 或 EMIR 的实验可能已完成请求范围，交付状态仍是 `not_requested`。工具失败与既有门禁阻断分开记录。通过 `findings` 和 `issues` 核查来源步骤、实测值、阈值和证据缺口。
- `timing` 分开显示 Setup、Hold 的最差余量、TNS、违例端点数及对应角。原始 `sta_setup_wns` 和 `sta_hold_wns` 沿用有符号最差余量的定义。最差角可能不同。报告的负零仍可能伴随真实违例。对照时只有身份可核对的同角路径才配对。
- `evidence` 包含阶段变化、物理验证、功耗和 EMIR。优先核对结构化总数、单位与覆盖范围。抽样路径、预览标记、缺失活动信息、合成电源模型均有局限。只有相同版图坐标系和来源可核对时才联查热点。
- `parameters.records` 区分默认、项目、创建时、当前、已执行步骤记录和工具配置值。修改后的参数尚未重跑时，当前设置可能不同于上次实际设置。

### 读懂终端中的实测值

默认输出和 `--plain` 使用相同的文本格式。`Measured` 先列目标和约束中的指标，再补充可用的 setup/hold 最差余量、功耗、填充前标准单元面积、裸片面积、综合面积、DRC 和 LVS 数量。`-` 表示缺测。`Current minus` 下只列可计算的非零差值及趋势，完整记录见 `--json` 的 `[0].quality.comparison`。`--plain` 与 `--json` 互斥。

| 指标 | 来源与用途 |
|---|---|
| `active_std_cell_area` | 取 placement、CTS、timing_optimization、routing 中最后有效的 `std_cell_area`（`um^2`），可作为最小化目标。填充与后续签核不会覆盖它。比较时要核对来源步骤与范围。 |
| `active_std_cell_count` | 同一组填充前步骤的 `std_cell_count`，仅用于观察趋势。 |
| `sizer_added_instances`、`sizer_removed_instances`、`sizer_changed_masters` | Sizer 在 timing_optimization 阶段新增、移除实例及更换单元类型的次数，仅用于观察趋势。可结合面积变化核对尺寸调整的影响。 |
| `power_analysis_computed_total_uw` | 功耗分析记录的动态与漏电功耗之和（`uW`）。综合估计和工具显示的舍入总值不能代替这条测量。 |

### 判断布线风险与面积调整

1. 布线前先看既有 QoR 报告的 `pre_route_early_warning` 和 `stage_trajectory`。这两个字段位于 `ecc report qor --json` 的 `[0].qor`。单独生成 QoR 报告默认会写文件。`WATCH` 表示需跟踪，`automatic_stop=false`。旧报告中的 `PRUNE` 也只保留为历史风险。没有独立硬阻断时继续收集布线后实测。单独的预警、负时序、早期溢出或一条 DRC 均不足以认定需扩面积。
2. 利用率取 `stage_trajectory.points` 中最近一次成功且有有效测量的填充前步骤，按 `step` 核对 `std_ut` 和该步的 `effective_std_cell_utilization`。Sizer 增长已计入实测时，不再乘一次后端增长系数。规划值 `floorplan.core_util`、布局目标密度和填充后占用率应分开看。
3. 布线后核对 `routing` 的 `route_la_total_overflow`、独立 `drc` 的 `drc_count`、LVS 和各角 STA。`metrics.lvs_count` 与 `evidence.physical.lvs.total` 表示总量。标记预览即使正好有 100 条，也不能用长度替代总数。总量缺失时保留未知。来源规则见[逐步骤指标参考](ecc-step-metrics.cn.md)。
4. ICS55 PDK v2 新项目常用核心利用率 0.40–0.50。没有明确值且以利用率确定外形时，可从 0.45 建立基线。保留用户已有设置和固定外形。普通降利用率策略要求实测分层溢出为正且独立 DRC 总数大于 1。每次只从现值减 0.05，下一步会低于 0.40 时停止，不使用 0.10–0.20 自动兜底。出现硬阻断仍应先查原因，调优预览不会改尺寸或执行试验。

历史案例中，blake2s 综合后有 20,792 个单元，频率 100 MHz，核心利用率 0.50。布线前严重度为 1.0，超过当次阈值 0.35。继续运行后，13 个角中最差 Setup 为 +0.038 ns、Hold 为 +0.088 ns，DRC 和 LVS 总数均为零，Harden 完成。电气告警仍需复核。此例说明应将预警、是否终止、后段实测和交付状态分开记录。

## 第二步，指定目标和约束

从 `comparison.catalog` 选择目标、方向和原生单位。下面的示例希望增加 Setup 余量、减小填充前标准单元面积，并为 Hold 余量设置下限。下限仅演示输入格式，实际值由项目要求决定。

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" \
  --compare "$BASELINE" --objective sta_setup_wns --objective active_std_cell_area \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0,"unit":"ns"}' \
  --json
```

- `--compare` 指向同一项目的另一条记录。差值为当前减基线。`--objective` 最多指定三个有明确优化方向的不同指标。最多指定十六条 `--constraint`，支持 `>=` 与 `<=`。相同指标和比较符的组合只能出现一次。约束余量为负时表示越界。
- `comparison.points` 记录可比性、原因、实测和约束余量。先核对 RTL、冻结输入、时钟约束、PDK、模型、工艺角、流程、工具构建、测量方法、活动、种子和预算。确认不同的条件分开处理，关键资料缺失时限制比较。不同口径的测量不求差。复用同一代次不会增加独立样本数。
- 在相同证据等级内看 Pareto 前沿。多参数共同变化只作整体对比。无目标时可以查实测和成本，无法据此对目标排序。
- 工作区执行范围不同时，`comparison.parameterChangeCount` 只统计两侧均有记录的已知差异。例如只跑到 STA 无法核对后续 EMIR 参数。出现 `parameter_evidence_incomplete` 时，对应的 `points[].parameterChanges` 为 `null`，即便仅列出一项差异也无法确认是单参数实验。

### 实例，为什么同一个参数会被选中又被撤回

`timing_opt.hold_margin` 是 Sizer 的优化输入。`sta_hold_wns` 是 STA 测到的最差 Hold 余量。两个量的单位都是 ns，修改前者并不能保证后者达标。

在一次 picorv32a 实验中，综合后有 13,962 个单元，采用 ICS55 v2 9T、100 MHz、核心利用率 0.45。对照与候选复用同一份前 9 步结果，从 `timing_optimization` 分别执行后 12 步。只改 Hold 优化余量。下表以候选为当前工作区，差值为候选减对照。

| 指标 | 对照 0.10 ns | 候选 0.05 ns | 差值 |
|---|---:|---:|---:|
| 13 角最差 Setup 余量 | +0.037 ns | +0.599 ns | +562 ps |
| 13 角最差 Hold 余量 | +0.095 ns | +0.051 ns | −44 ps |
| 填充前标准单元面积 | 58,603.32 μm² | 56,546.28 μm² | −2,057.04 μm² |
| 估算总功耗 | 1,055.5826 μW | 1,043.9831 μW | −11.5995 μW |

两组裸片面积相同，DRC 与 LVS 均为 0，仍有电气告警。功耗沿用同一活动假设。再次从相同前缀验证 0.05 ns，13 个角摘要和 21 项指标一致。换设计、时钟或布局后需要重新验证。

要从基线规划下一次实验，把 `BASELINE` 设为当前工作区，把已完成的试验 ID `TRIAL` 传给 `--compare`。这里的差值方向与上表相反。`comparison.baselineId` 固定了差值的参照，`tuning.selection.workspaceId` 则指向 ECC 从项目历史中选出的建议来源，两者可以不同。

```bash
ecc report tuning --project "$PROJECT" --workspace "$BASELINE" \
  --compare "$TRIAL" --objective sta_setup_wns \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}' \
  --set timing_opt.hold_margin=0.05 --json
```

同一批实测在 Hold 下限为 0 ns 时给出 `verify_project`，建议独立复验 0.05 ns。上面的 0.095 ns 下限要求至少 95 ps，候选只有 51 ps。此时 `parameters.preview.valid=true`，但 `tuning.action=review_constraints` 且 `tuning.selection=null`。保留原基线，清除上次推荐。始终按项目实际约束选择候选。

## 第三步，解读下一轮实验

先读 `tuning.action` 和 `tuning.reasons`，再看 `tuning.selection`。一次查询只有一个动作，至多选中一个参数变化。选中项给出 `key`、`from`、`to` 和来源。为空时，先处理原因，不从其他参考值自动填入参数。

| 动作 | 接下来做什么 |
|---|---|
| `resolve_blockers`、`review_evidence` | 排查既有阻断、执行异常、测量缺失、证据矛盾或参数漂移。 |
| `select_objectives`、`review_constraints` | 选定优化指标，核对实际量纲、下限、上限和缺测项。 |
| `verify_project` | 在独立工作区验证可比项目记录支持的单参数变化。 |
| `replay_project` | 对观测到的变化先核验环境和输入，再复现实验。 |
| `inspect_benchmark` | 查看匹配的基准实验版本、样本数和单参数变化，在本项目单独验证。 |
| `inspect_reference`、`run_control` | 检查相关参考资料或补跑受控基线，积累本项目证据。 |
| `review_tradeoffs`、`no_improvement` | 查看不同目标的得失和反例。若尚无明确改善，保留当前基线。 |

项目实测优先。选中项目复验时，`comparison.experiments` 只保留与选中项一致的 `verify` 或 `replay` 记录，列出参考工作区、改善项、牺牲项、重复和反例。其他动作下该数组为空。候选需能在当前工作区合法预览。核对步骤记录和当前值是否一致，修改后是否被配置覆盖，能否通过范围和作用域校验。

可选基准证据来自 `$PROJECT/analysis/agent_priors.json`。只有能核实版本、工具、工艺、参数和测量条件的单参数对照才可能用于预览。基准项的 `workspaceId` 为空。缺少可比记录时，汇总统计、QoR 诊断和默认值只能作为核查线索。既有门禁阻断或关键证据冲突时先处理原因。

`tuning.references` 解释哪些项目、基准、QoR 或默认值支持选中项、发生冲突、暂缓采用或仅供参考。`origin` 可标明基准版本或 QoR 原因代码，`samples` 说明样本量。最多展示 48 条，`omitted` 给出未展示数量。

当 `tuning.reasons` 出现 `qor_coupled_parameters` 时，QoR 处方包含多项联动调整。ECC 会排除这组处方及其中单项的提示，保留完整诊断。独立的项目单参数对照仍可参与评估。

### 核对参数是否受支持

用 `ecc param show "$KEY" --json` 查看单个参数，或用 `ecc param list --all --json` 查看完整目录。调优报告的 `parameters.records` 也提供 `firstAffected` 和 `support`。

读取 `ecc param list --plain` 的客户端可以按原行协议解码后，将 `support_literal` 解析为同一份 JSON 对象。`first_affected` 仅在确定了最早步骤时出现。缺少字段的旧目录无法证明原生支持或已消费该参数。需要核实本次执行时，请带上 `--project` 和 `--workspace`。

- `firstAffected` 是最早受影响的步骤。无项目时按默认 RTL2GDS 流程推算。有项目时按所选流程，指定已有工作区时按实际步骤账本。例如，完整流程中的 `route.bottom_layer` 还影响前期布局，最早从 `pre_floorplan` 开始失效。
- `support.catalogued` 表示 ECC 已登记参数。`native` 标明原生接口为 `supported`、`unsupported` 或 `unknown`。`basis=source` 和 `sourceVersion` 表示查验过对应版本的原生源码。目前核查覆盖 iRT 的 JSON 选项和 Sizer 的 Hold 余量、RC 模式。已知不支持的键无法用于调优，整批预览会返回 `unsupported_native_parameter`。
- `recommendable` 仅表示通过静态筛选。即使原生接口支持该字段，也需核对本次工具是否读取了它，以及独立对照是否有收益。`consumption=unknown` 和 `improved=null` 表示尚无此类结论。生成配置和步骤记录本身无法证明两者。
- `consumption=observed` 要求当前已提交代次有对应尝试的回执，且步骤参数、生成配置和原生选项报告一致。iRT 核对 JSON 输入。Sizer 按参数核对本次全部成功的 Hold 调用。Setup 和驱动修复的同名行、合并日志、其他代次回执不能用来证明当前 Hold 设置。原生使用 SPEF 回退时不能据此认定指定的 RC 模式生效。缺少回执时保留未知。
- `timing_opt.hold_margin` 以 ns 为单位，允许为零，拒绝负值。完整流程中此参数和 `timing_opt.hold_rc_mode` 的最早失效步骤均为 `timing_optimization`。
- Sizer 的 VT 后缀、RC 角和标定值属于模型输入，不参与自动推荐。手动更换模型时请使用对应 PDK 的标定数据。预览会按同一批修改的最终模式检查依赖。选择 `global_routing` 需要有效的分层 RC。选择 `placement` 时可以省略整对线阻与线容，显式配置时则要同时提供角名和两个有限正数。旧账本中表示未配置的零仍可读取。只改未启用的模型会返回 `parameter_not_applicable`。
- `scope.fullFlow=true` 表示受检查的流程范围覆盖到末步。派生工作区即使完成 Harden，原签核记录仍可能限定为 `continued_from_step`。调优结果会保留 `states.delivery=not_requested`，该记录可供筛选和复验。交付前另行核对完整 RTL2GDS 签核包。

以下是 `ecc param show route.RT.-enable_timing --json` 在一个 ECC 构建中的首条记录节选。`sourceVersion` 标识核查过的 ecc-tools 源码版本。升级后请重新查询。

```json
{
  "param": "route.RT.-enable_timing",
  "firstAffected": "routing",
  "support": {
    "schemaVersion": 1,
    "catalogued": true,
    "native": "unsupported",
    "basis": "source",
    "sourceVersion": "1442fd498386e048527e144857bfc4f11ee4b5d0",
    "consumption": "unknown",
    "improved": null,
    "recommendable": false
  }
}
```

## 第四步，预览并单独复验

确认选中项后，可在 Studio 或 Web 手动带入预览。CLI 中将 `KEY` 和 `VALUE` 设为核对过的参数键和目标值，再运行以下命令。也可以从 `parameters.records` 自行选择参数预览。

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" \
  --compare "$BASELINE" --objective sta_setup_wns --objective active_std_cell_area \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0,"unit":"ns"}' \
  --set "$KEY=$VALUE"
```

`--set` 只预览，可重复传入最多十六个不同参数。预览会核查参数范围、作用步骤及多个参数对同一字段的冲突。检查 `parameters.preview.valid`、`errors`、`firstAffected`、`retained`、`affected`、`invalidated` 及 `cost`。不支持直接修改的工艺和路径类设置应通过现有受管入口处理。

用既有项目操作创建独立对照，保持其余条件一致。真实运行完成后重新查询该项目。结合前后差、重复基线的波动、用户约束和原有签核流程决定是否采纳。项目调优不会执行、写参数、剪枝、导出或覆盖默认值。

### 让下一轮实验有可核对的输入

普通执行会在原有事件流中记录 ECC 构建、线程数、并行配置和完成步骤的代次。需要严格对照时，在基线和候选的启动进程都设置 `ECC_TUNING_VERIFY_INPUTS=1`。使用同一进程级 PDK 根、工具、线程与并发限制。以下命令会创建并执行工作区，仅在准备开展新实验时使用。

已有基线时跳过下面的首次运行。

```bash
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" --workspace "$BASELINE"
```

在准备派生的基线上重新预览，带上当前项目的目标和约束。下面继续使用示例目标，下限和待试值都需换成项目实际值。

```bash
ecc param show "$KEY" --project "$PROJECT" --workspace "$BASELINE" --json
ecc report tuning --project "$PROJECT" --workspace "$BASELINE"   --objective sta_setup_wns   --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}'   --set "$KEY=$VALUE" --json
```

使用 `parameters.preview.firstAffected` 作为 `FIRST_STEP`，核对 `valid=true`、实际变化、保留步骤、预算和约束。没有有效变化或起点时不要派生。`CANDIDATE` 必须是未使用的新 ID。先确认前一条命令成功再执行下一条。

```bash
ecc workspace fork "$BASELINE" "$CANDIDATE" --from "$FIRST_STEP" --project "$PROJECT"
ecc param apply --project "$PROJECT" --workspace "$CANDIDATE" --set "$KEY=$VALUE"
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" --workspace "$CANDIDATE" --resume
```

继承步骤沿用原代次，后段启动时的记录无法替代前段缺失的凭据。若核验资料不足，保留测量和不完整原因。旧记录不会用当前安装的版本回填。

开启核验后，`run.started.data` 中的 `tool_identity_schema=1` 与 `tools` 记录可核实的原生程序内容摘要，`process_identity` 记录标准 PDK、技术文件和有序 Liberty 输入。需要进程通过 `ECC_PDK_ROOT` 或 `CHIPCOMPILER_ICS55_PDK_ROOT` 明确绑定同一标准 ICS55 v2 根目录。自定义模型、无法识别的构建或文件变化会留下缺口。该记录仅覆盖启动时核对的文件，未覆盖系统库、GPU 驱动和全部 Python 依赖。无波形功耗在分析器、约束和活动模式可核实时仅按估算值比较。

这项核验会增加启动读取量。一次 ICS55 v2 9T 全流程读取约 2 GB 的工具和工艺文件，摘要约 2.3 KB，原文件不复制到分析目录。普通报告查询不进行该读取。支持的 iRT 选项有独立的小型消费记录，随路由代次封存。线程数、报告开关和中间结果导出可以手动修改，但不参加 PPA 候选排序。

### 从中间步骤复跑

`--resume` 从首个未成功的步骤继续。若预览确认起点为 `routing`，且只需验证到 STA，可在新候选上用下列命令替换 `--resume` 那行。两种入口选一种。只跑到 STA 时，后续功耗或交付信息可能缺失。

```bash
ECC_TUNING_VERIFY_INPUTS=1 ecc run --project "$PROJECT" \
  --workspace "$CANDIDATE" --from routing --to sta
```

完成后用相同目标和约束重新查询候选，传入 `--compare "$BASELINE"`。检查 `scope.completedSteps`、各项测量和 `states.delivery`。需要验证修改收益时，另建一个保留原值的对照，从相同起点运行相同范围。

派生保留起点之前的已提交结果。封存响应可能记有原工作区路径，ECC 会校验来源链、代次、清单和摘要后再使用候选中的副本。遇到 `Invalid committed design path` 或校验失败时，先核对 `ecc version --json`、来源工作区和缺失或损坏的产物。修复来源后从可信基线重新派生。请勿改写 `.generations` 中的响应、清单或设计文件。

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
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --refresh-index
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --clear-index
```

`--refresh-index` 与 `--clear-index` 互斥。本地 CLI 显式刷新时才在 `$PROJECT/analysis/ecc-quality-index.v1.json` 原子替换本次窗口的派生摘要。总大小上限 4 MiB，超限可缩小窗口。摘要含工作区 ID、版本、指标、执行和资源事实及上下文摘要，不复制网表、版图、日志、详细路径、完整配置或建议。清理只移除可识别的 ECC 索引，保留目录和其他文件。原有 workspace 的 `analysis` 工件继续作为来源，无需额外文件。Studio 和 Web 不提供写索引的接口。

每次查询均以现有证据重新计算，索引供核对和外部整理。`history.index` 区分未建立、当前、部分覆盖、过期及损坏。更换 EDA、模型、工艺、输入或指标方法后复查来源。保留原工作区或归档才可重放历史，索引不承担备份和恢复。

## 可选，更新基准实验数据

项目中的单次运行、参数预览和资源估计都不依赖外部基准。要引入其他实验的对照数据，请在 `ecc-benchmark-suite` 根目录中使用能导入同版 ECC Python 包的解释器执行以下命令。

```bash
python3 bench.py calibrate-priors --calibration-results "$CALIBRATION" \
  --tuning-evidence --out "$OUT" --json
```

- `CALIBRATION` 指向同一版本的 `calibration_results.json`。保留旁边的 `calibration_plan.json`、`param_catalog.json` 及 `runs/<试验ID>/project/<工作区ID>/`。记录缺少 `release_id` 时显式加上 `--release ID`。
- `OUT` 是校准源、工程和工作区以外的独立可写目录。检查新生成的 `$OUT/agent_priors.json` 后，再由项目维护者将这一份文件放入 `$PROJECT/analysis/agent_priors.json`。该操作独立于刷新索引。项目调优不会自动安装先验，也不从 `ECC_AGENT_PRIORS_PATH` 或 QoR 参数指定的路径加载它。
- 只读取至多 4 MiB 的文件和至多 4096 条单指标对照记录。需有可复核的 `extensions.project_tuning` 及证据摘要。旧版 `recommended_by_goal` 聚合值无法单独支持预览。升级工具、PDK 或测量方法后，用新版本实验重新生成数据，保留旧记录供追溯。

检查 `provenance.measurement_basis` 标注的测量口径和 `provenance.calibration_states` 的统计。规模用成功综合的 `synthesis_cell_count`。布线前风险参考最近有效步骤的利用率，最终利用率取 `routing` 的 `effective_std_cell_utilization`。面积增长使用 `routing` 的 `std_cell_area` 与综合的 `synthesis_cell_area` 之比。

只有恰好指定一个优化目标且没有附加用户约束时，才尝试匹配基准候选。例如，可单独查询 `ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --objective sta_setup_wns`。保留实际项目所需的约束。上面的双目标、带约束示例仍可使用项目实测。

对照和变体必须是不同运行，只有一个参数发生变化。版本、构建、工具、PDK、基线设置、指标、单位和测量条件都需可核实。只有同一工作区、运行、步骤结果摘要和测量代次的原始发布记录可以补全缺失的构建信息。变体在指定目标上须同时优于对照和当前工作区。身份不明、同设置出现反例、预览不通过或有项目反例时，不会据此选取基准参数。多个候选值同时成立时，`review_tradeoffs` 提示人工权衡。

替换基准文件后重新查询，检查 `tuning.action`、`selection`、`reasons` 和 `decisionDigest`。仅当 `action=inspect_benchmark` 且 `selection.source=benchmark` 时，本轮才选中基准试验供核查。文件变化可以只改变决策摘要，已有项目测量和索引仍然相同。

## 接口和错误

`ecc report tuning` 与兼容别名 `ecc report quality` 共用参数和输出。成功的 `--json` 返回单元素数组，`[0].report` 仍为 `"quality"`，`[0].quality.schemaVersion` 为 1，`analysisVersion` 为 `ecc.quality/1`。CLI 的 JSON 记录预算为 4 MiB。旧版报告没有 `tuning` 时，仅展示历史事实及参考信息，不从 `comparison.nextAction` 或旧实验列表推导参数建议。

`comparison.dataDigest` 标识本次对照数据，`comparison.policyDigest` 标识规则、目标和约束。`tuning.ruleVersion` 为 `ecc.tuning/1`，`tuning.decisionDigest` 用于追踪证据和本次选择。调整约束可改变下一步动作，保留原始测量。

方案级校验失败会在有效报告中返回 `parameters.preview.valid=false` 和逐项错误。无效请求、证据不可用或读取中途发生变化时，命令返回非零并使用 `QUALITY_INVALID`、`QUALITY_UNAVAILABLE` 或 `QUALITY_STALE`。集成端可用隐藏选项 `--expected-revision` 传入 `workspaceRevision`，拒绝过期预览。查询结束前会复查项目和参与分析的工作区。即使原先缺失的证据在读取期间刚发布，也可能返回 `QUALITY_STALE`。遇到并发更新请重新加载后查询。

Studio 通过受管工作区的 IPC 读取。Web 使用已授权项目的 `POST /api/projects/:projectId/workspaces/:workspaceId/quality`，请求可包含 `compare`、`objectives`、`constraints`、`overrides`、`historyLimit`、`expectedRevision`。空对象可查询当前报告。过期响应为 409。

参阅 [QoR 参考手册](ecc-qor-ref.cn.md)、[PPA 探索](ecc-ppa-dse-guide.cn.md) 和 [CLI 用户指南](ecc-user-guide.cn.md)。
