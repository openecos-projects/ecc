# ECC QoR 参考手册（质量评分 · 可行性门禁 · 证据与诊断）

下文路径中的 `NN` 表示步骤序号。请从工作区 `home/flow.json` 的对应 `steps[].directory` 读取实际目录名。

本文整理 ECC 当前 QoR 方案（**ECC-QoR V5**，报告 `schema_version: 3`），面向使用 ECC CLI 与 ECOS Studio 的工程师：分数怎么算、报告怎么读、参数怎么配、诊断怎么用。全部公式、阈值与默认值均与当前实现一致。

- 命令用法与安装 → [ECC CLI 用户指南](ecc-user-guide.cn.md)；从零上手 → [入门教程](ecc-tutorial.cn.md)
- 每步工具配置参数 → [ECC Flow 工具配置参考](ecc-config-ref.cn.md)
- 步骤指标、单位和原始数据 → [逐步骤指标参考](ecc-step-metrics.cn.md)
- [项目调优](project-tuning.md)对比工作区实测值，预览参数变化和资源开销。
- 本文不要求 flow 跑完：跑到哪一步，QoR 就评估到哪一步（未执行的步骤按"未验证"处理，见 §2.2）。

## 0. 一图看懂

```mermaid
graph LR
    A["各步骤产物<br/>qor_metrics.json / qor_summary.json<br/>power_analysis.step.json"] --> B["ECC QoR V5 引擎<br/>（唯一计算方）"]
    B --> C["home/qor_report.json<br/>每步成功后自动刷新"]
    C --> D["ECOS Studio<br/>（渲染方：五维分解/门禁/诊断）"]
    B --> E["ecc report qor<br/>文本报告 → signoff/*.txt"]
```

三条设计原则，理解了它们就读懂了全部输出：

1. **质量 ≠ 可行性 ≠ 证据**（§2）。五个质量分数再高，只要一条阻断性物理签核门禁失败，最终总分即为 0。可行性尚未验证时，最终评分为 NOT_RATED，此时可用进度分了解当前结果。
2. **相对基准，跨设计可比**（§3）。布线质量按"相对几何下界（HPWL）的膨胀率"评分，而不是绝对线长阈值——大设计的 50000 µm 布线与小设计的 3000 µm 可以直接比较。
3. **缺数据 = 显式 UNKNOWN**（§2.3）。"测得 0"（如 DRC 违规数为 0，是好消息）与"没测到"（步骤没跑/报告损坏，是未知）严格区分，后者绝不折算成 0 分。

## 1. 快速上手

### 1.1 在哪里看 QoR

| 入口 | 产物 | 刷新时机 |
|---|---|---|
| flow 引擎自动写 | `<workspace>/home/qor_report.json`（机器可读，schema_version 3，见 §10） | 每个步骤成功后（含跳过已成功步骤时）自动刷新 |
| `ecc report qor` | `<workspace>/signoff/<design>_qor_report.txt` | 默认还会用同一份快照刷新 `home/qor_report.json`（失败仅告警）。指定 `-o PATH` 时只写指定的报告。 |
| `ecc report qor --json` | `[0].qor` 中的当前分析 | 默认只读（`status=ok`，无 `path`）。指定 `-o PATH` 时只写指定的报告（`status=written`，含 `path`）。 |
| ECOS Studio | 项目看板 QoR 卡、五维分解、诊断列表 | 读取 `home/qor_report.json`，无报告或陈旧时显示 NOT_RATED（§10.2） |

```bash
ecc report qor --project gcd          # 写 signoff/gcd_qor_report.txt
ecc report qor --compare ws_0001      # 对比基线工作区并输出 QoR Delta
ecc report qor --plain                # key=value 摘要（脚本可解析）
ecc report qor -o /tmp/qor.txt        # 自定义输出路径
```

`--plain` 摘要字段：`overall_score`（总分或 null）、`qor_status`（GREEN/YELLOW/ORANGE/RED/FAIL/NOT_RATED）、`gate_status`（可行性状态）、`dimensions[]`（各维度 score/state）。

### 1.2 阅读报告

先看 `feasibility.verdict` 和 `closure_gap`。CLI 的 `gate_status` 输出 `PASS`、`TIMING_FAIL`、`PHYSICAL_FAIL` 或 `INCOMPLETE`。旧字段 `feasibility.status` 保留用于评分兼容。使用 `-o comparison.md` 可导出 Markdown 判定和收敛差距表。再查看已评估维度中的最低分及其特征来源（§3），结合诊断选择要验证的干预措施（§7）。§4.4 给出了 balanced 档案的计算示例。

## 2. 三层语义：质量、可行性、证据

### 2.1 物理质量 Qphys（五维坐标）

```
Qphys = (Q_T, Q_I, Q_A, Q_P, Q_R)，每维 ∈ [0, 100] 或 null（显式 UNKNOWN）
```

| 维度 | 主要依据 |
|---|---|
| 时序 | 有符号 setup/hold 裕量、setup TNS、电气违规数 |
| 互连 | 线长膨胀、布局拥塞、布线溢出与违规、每引脚过孔数 |
| 面积 | 填充前核心逻辑利用率、后端面积增长 |
| 功耗 | 总功耗相对预算或基线的比例 |
| 鲁棒性 | 时钟分布、跨角裕量极差、IR/EM 与耦合 |

证据不足的维度为 UNKNOWN，计算总分时略去其权重。

### 2.2 物理可行性 Feasibility

可行性回答"这个版图能不能签核出货"，由适用的阻断门禁归约（详见 §5）：

```
PHYSICAL_FAIL（任一阻断门禁 failed）≻ UNKNOWN（证据损坏）≻ NOT_VERIFIED（步骤未执行）≻ PASS
```

- **PHYSICAL_FAIL ⇒ 总分恒为 0**：不可制造的设计不能靠面积/功耗高分掩盖。
- **未验证 ≠ 失败**：某签核步骤没跑成功 → `NOT_VERIFIED`；步骤成功但证据缺失/损坏（如 hold 报告缺失——ECC 的 hold STA 输出是可选的）→ `UNKNOWN`。两者均不给出最终分（NOT_RATED），都不是失败。

### 2.3 缺失数据三态

| 状态 | 含义 | 例 |
|---|---|---|
| 测得 0 | 物理量被成功测量且为 0，高置信证据 | `drc_count = 0`、`egr_total = 0` |
| UNKNOWN | 步骤执行了但报告缺失/损坏/不可解析 | qor_metrics.json 缺失 → 相关维度 null |
| NOT_APPLICABLE | 前置步骤被有意省略或结构前提不满足 | 预算和基线均缺失的 Q_P；网络群体不兼容时的跨阶段比值 |

## 3. 五维怎么算

以下公式采用默认校准。clip(x) 把 x 限制在 [0, 1] 内。成本函数 C(x; a,b) = clip((b−x)/(b−a)) 在 x ≤ a 时为 1，到 b 时线性降至 0。

### 3.1 时序质量（Q_T）

取 `sta_setup_wns` 的有符号最差 setup 裕量 WS，时钟周期 T 必须为正，单位 ns。钳位后的 WNS = min(0, WS)。WS ≥ 0 时按 (WS/T, 分数) 三点 (0, 50)、(0.05, 90)、(0.10, 100) 分段线性插值，之后保持 100。WS < 0 时令 w = max(0, 1 − |WS|/(0.20T))。有 setup TNS 时 setup 分为 50·(0.7w + 0.3/(1 + ln(1 + |TNS|/T)))，缺失 TNS 时为 50w。

hold 直接使用物理时间，与 T 无关。按 (−0.20 ns, 0)、(0 ns, 50)、(+0.03 ns, 100) 插值，两端截断。缺少 hold 时仅用 setup 分。两种裕量均非负时按 setup 75%、hold 25% 加权，只要一方为负就取较低分。最后乘以 1 − P_drv。令 D 为转换时间、电容、扇出违规数之和，P_drv = min(0.30, 0.04·ln(1+D) + 0.5D/max(100, 网络数))，缺少网络数时分母取 100。没有正违规数时惩罚为零。负裕量或维度分低于 60 为 FAIL。setup 或 hold 余量偏小或维度分低于 80 为 WATCH。通过这些检查后，setup WS 超过 0.20T 为 OPPORTUNITY。

### 3.2 互连质量（Q_I）

布局阶段使用 GRWL/HPWL。网络集合兼容时，RWL/HPWL = (GRWL/HPWL)·(RWL/GRWL)。分母缺失或非正时该比值未知。CTS 会改变网络总数；`F_RT_I_SIGNAL` 仅比较信号线长膨胀，可排除时钟树新增网络的影响。

EGR 优先使用仅覆盖核心区的测量；缺少核心区数据时使用布局阶段的整体统计。设 N 为核心区 GCell 数，严重度 S 取下列可用项的最大值，全部缺失时取 0。

| 项目 | 对 S 的贡献 |
|---|---|
| S_rudy | clip(RUDY_max) |
| S_frac（溢出范围） | clip(发生溢出的核心区 GCell 比例 / 0.02) |
| S_vol（溢出总量） | clip(EGR_total / max(50, 0.03N))，缺少 N 时为 clip(EGR_total/100) |
| 0.6·S_peak（加权峰值） | 0.6·clip((EGR_max − 2)/20) |

布线前 Q_I = 100·C(膨胀率; 1.25, 1.75)·(1−S)。布线后优先使用兼容的总膨胀率，其次用信号布线长度 / 布局 HPWL，再其次用布局膨胀率及布局校准区间。对 Q_wl、Q_cong 和 Q_via 按下表求加权平均，分母取可用项的权重之和。

| 分项 | 权重 | 分数 |
|---|---:|---|
| 线长 | 0.55 | 100·C(膨胀率; 1.25, 1.85) |
| 拥塞 | 0.30 | 100·(1−有效严重度) |
| 过孔负担 | 0.15 | 100·C(`F_RT_VIA_PER_PIN`; 2.5, 5.0)，即过孔数除以正的引脚数，为无量纲比值 |

有层分配溢出量 LA 时，有效严重度取 clip(LA/max(50, 0.02N)) 与历史严重度的较大值，缺 N 时分母取 100。若 LA = 0 且详细布线违规数 DR 为 0 或缺失，历史严重度为 min(0.15, 0.35S)，其余情况为 0.5S。缺少 LA 时，DR = 0 则用 min(0.25, 0.5S)，否则用 S。加权分再乘以 1 − P_dr，DR 为正时 P_dr = min(0.80, 0.20 + 0.15·ln(1+DR))，其余情况惩罚为零。

### 3.3 面积质量（Q_A）

利用率取填充前标准单元逻辑面积 /（核心面积 − 宏单元面积），缺少对应版图数据时使用报告中的核心利用率。该计算排除 IO 焊盘和填充单元的干扰。下限 L 默认为 0.45，当焊盘面积大于核心面积，或有焊盘且裸片面积大于核心面积的 2.5 倍时，自动放宽到 0.30。Q_util 从利用率 0 时的 0 分线性升至 L 时的 100 分，至 0.78 保持满分，再线性降至 0.90 时的 0 分。有相对于初始标准单元逻辑面积的后端面积增长倍数时，Q_grow = 100·C(增长倍数; 1.20, 1.60)，Q_A = 0.60 Q_util + 0.40 Q_grow。否则只取 Q_util。

综合单元数小于 1,000 时，增长阈值分别提高到至少 1.35 和 1.85。按内置先验，MPC66 综合单元数小于 2,000 时，若受焊盘限制，或标准单元利用率、核心利用率任一不超过 0.25，则 L 降到 0.12。

### 3.4 功耗质量（Q_P）

用总功耗（动态功耗 + 漏电功耗）除以正的申报预算，两者需使用相同单位（`qor_power_budget_w` 单位为瓦）。缺少预算时可使用 `qor_power_baseline_w` 作为参考。两种参考均缺失或总功耗未知时 Q_P 为 null。功耗不超过参考值的 70% 得 100 分，之后线性降至 100% 时的 60 分，再降至 130% 时的 0 分，超过 130% 仍为 0 分。报告记录功耗来源（签核测量或综合估计）。

### 3.5 鲁棒性质量（Q_R）

按下表对可用项重新归一加权；全部缺失时 Q_R 为 null。

| 分项 | 权重 | 分数 |
|---|---:|---|
| CTS | 0.30 | 优先取 100·C(skew/T; 0.05, 0.12)。缺失时取 100·(1−clip(不平衡度))，不平衡度 = max(0, B_max−B_min−1)/max(4, B_max)。 |
| PVT | 0.30 | 对可用的 setup 和 hold 跨角极差分取平均。setup 用 100·C((max WS−min WS)/(T−min WS); 0.50, 0.85)，分母为最慢路径延迟，仅改变周期不会改变该比值。hold 用 100·C(max hold−min hold; 0.20, 0.50)，单位 ns。 |
| IR/EM | 0.25 | EMIR 压降占电源电压的比例得分为 100·C(压降比例; 0.02, 0.10)。EM 违规数 E 为正时再乘以 1−min(0.50, 0.15·ln(1+E))。 |
| SI | 0.15 | RCX 耦合电容占总电容的比例得分为 100·C(比例; 0.45, 0.75)。 |

### 3.6 维度状态映射

质量坐标 → 展示状态（timing 维除外，用 §3.1 的 TimingState）：`≥80 → PASS`；`60–80 → WATCH`；`<60 → FAIL`。

## 4. 总分 Q_summary 与状态色

### 4.1 计算规则

```
Q_summary = 0.0                          若 Feasibility = PHYSICAL_FAIL（否决不变量）
          = null（NOT_RATED）            若 Feasibility ∈ {NOT_VERIFIED, UNKNOWN}
          = null（NOT_RATED）            若 PASS 但没有任何可评估维度
          = 0.80 · Σ(w_d · Q_d) / Σ(w_d) + 0.20 · min(Q_d)        其余情况——只在"已评估维度"上归一
```

**权重重归一**是本方案的关键语义：Q_P 为 null（缺少功耗参考值）时，其余维度权重按和归一，满分设计照样得 100——不会像旧方案那样因缺功耗数据被封顶在 75 分。

覆盖率 `coverage` 为已评估维度的原始权重之和。覆盖率小于 1 时，`band_provisional` 为 true，状态色仅反映已评估维度。

### 4.2 设计意图档案（profile）

四个预置权重档案（`qor_profile` 参数选择，§8）：

| Profile | Q_T | Q_I | Q_A | Q_P | Q_R |
|---|---|---|---|---|---|
| `balanced`（默认） | 0.30 | 0.25 | 0.15 | 0.15 | 0.15 |
| `timing_critical` | 0.45 | 0.20 | 0.10 | 0.10 | 0.15 |
| `low_power` | 0.20 | 0.15 | 0.15 | 0.35 | 0.15 |
| `area_optimized` | 0.20 | 0.25 | 0.35 | 0.10 | 0.10 |

### 4.3 状态色

`GREEN ≥90` / `YELLOW ≥75` / `ORANGE ≥60` / `RED <60`；阻断门禁失败 → `FAIL`（分数 0）；未评级 → `NOT_RATED`（分数 null）。ECOS Studio Home 的 pass/fail 线是 60 分，恰与 RED 边界重合。

时序和互连是主要维度。`low_power` 还优先考虑功耗，`area_optimized` 还优先考虑面积。时序或互连低于 40 时为 RED。主要维度低于 60 或次要维度低于 40 时最高为 ORANGE。次要维度在 [40, 60) 时，若已评估的时序与互连均不低于 75，最高为 YELLOW，否则最高为 ORANGE。覆盖率低于 0.70 也会将 GREEN 限制为 YELLOW。这些上限只影响等级。

### 4.4 计算示例

若可行性为 PASS，采用 balanced 权重，各维分数为 (100, 100, 100, null, 50)，则覆盖率为 0.85，加权平均为 77.5/0.85 = 91.18。总分为 0.80·91.18 + 0.20·50 = 82.94。鲁棒性为 50 分，状态色最高为 YELLOW。若可行性为 NOT_VERIFIED 或 UNKNOWN，`scalar_summary` 的分数仍为 null，状态为 NOT_RATED；可选的 `interim_summary` 可根据已评估维度给出进度分。阻断性物理签核失败时最终分数仍为 0。

## 5. 可行性门禁（12 条）

| 门禁 | 阶段 | 输入指标 | 通过谓词 |
|---|---|---|---|
| GATE_DRC | DRC | `drc_count` | == 0 |
| GATE_LVS | LVS | `lvs_count` | == 0 |
| GATE_ANTENNA | Antenna | `antenna_violation_count` | == 0（要求 `antenna_signal_net_count > 0`、`antenna_gate_pin_count > 0`；仅当流程含 `antenna_check` 时评估） |
| GATE_LEC | LEC | `post_route_lec` 结果 JSON | `status == "proven"`（仅当流程含 `post_route_lec` 且未 `Skipped` 时评估） |
| GATE_SETUP_SLACK | STA | `sta_setup_wns`（WS） | ≥ 0.0 ns |
| GATE_HOLD_SLACK | STA | `sta_hold_wns`（WS） | ≥ 0.0 ns |
| GATE_SETUP_NVP | STA | `sta_setup_violation_count` | == 0 |
| GATE_HOLD_NVP | STA | `sta_hold_violation_count` | == 0 |
| GATE_MAX_TRANSITION | STA | `sta_max_transition_violation_count` | == 0 |
| GATE_MAX_CAPACITANCE | STA | `sta_max_capacitance_violation_count` | == 0 |
| GATE_MAX_FANOUT | STA | `sta_max_fanout_violation_count` | == 0 |
| GATE_HARDEN_ARTIFACTS | Harden | `harden_artifact_missing_count` | == 0（GDS/LEF/LIB 齐全） |

要点：

- STA 测量 setup 和 hold 门禁，`timing_optimization` 负责相应的 Sizer 修复。选择措施前应先核对路径和约束（§11）。
- **RCX 不是门禁**——寄生提取的 corner 覆盖进**证据指数**（§6），提取缺失会压低证据等级或触发 UNKNOWN，但本身不构成物理失败。
- 门禁不可用（`unavailable`）分两种：`not_verified`（该步骤未成功执行）与 `corrupt`（步骤成功但证据缺失/损坏）。前者 → 总体 NOT_VERIFIED，后者 → UNKNOWN，都不是 FAIL。
- 中间步骤的异常（布线中的 DR 违规、布局拥塞溢出）只触发特征级 WATCH/FAIL 诊断，不触发 PHYSICAL_FAIL——只有**最终签核检查**持续失败才算。
- **setup/hold slack 门禁按逐 corner 评估**：读取逐 corner 的 `qor_summary.json` 并与总汇总 `sta_setup/hold_wns` 及违规数交叉校验：任一 corner 失败 → FAIL（最差 corner 决定）；有效 corner 少于 `sta_expected_corner_count`、slack 偏差超过 1.5 ps 或违规总数不一致 → `corrupt`（UNKNOWN）并附带 `reason`。完全没有逐 corner 摘要的工作区仍由总汇总决定。
- 时序门禁附带完整 slack 视图：`ws_ns`（有符号）、`wns_ns`（钳位）、`tns_ns`、`nvp`、`worst_corner`。
- 在步骤签核摘要与 `home/checklist.json` 中的 `qor.sta.drv_clean`（`blocking: false` / `policy: "warn"`）以及工作区门禁 `GATE_MAX_TRANSITION`、`GATE_MAX_CAPACITANCE`、`GATE_MAX_FANOUT`（`blocks_tapeout: false`）均为告警模式：可在不触发 `PHYSICAL_FAIL` 或将综合评分归零的前提下暴露 DRV 违例。

## 6. 证据完整性指数 I_E

```
I_E = 100 × E_integrity × E_coverage × E_consistency（乘性合成，故意保守）
状态：HIGH ≥90 / MODERATE ≥70 / LIMITED ≥50 / INSUFFICIENT <50 / NOT_VERIFIED
```

| 分量 | 公式 | 说明 |
|---|---|---|
| E_integrity | 1 − (解析失败 + 无效 selector) / (已分析步骤 + 解析失败) | 各步 qor_metrics.json 的解析健康度与溯源有效性 |
| E_coverage | STA corner 装载率与 RCX SPEF 覆盖率的均值 | 装载 = 期望 − 缺失；任一域无期望 → 该域不计 |
| E_consistency | C1–C3 通过率（见下） | 语义一致性检查 |

一致性检查：

- **C1**：`RWL ≥ place_hpwl`（网群体兼容时才计，INCOMPATIBLE → 不适用）；
- **C2**：`(WS ≥ 0) ⇔ (NVP = 0)`（同 scope/corner/端点总体时才计，防假扣分）；
- **C2b**：逐 corner 的 `(WS ≥ 0) ⇔ (NVP = 0)`（setup 与 hold）以及逐 corner 与 STA 总汇总的一致性检查（与 slack 门禁同口径；缺失 corner 时跳过，该情况已由 E_coverage 扣分）；
- **C3**：`via_count > 0 ⇒ RWL > 0`（单向拓扑健全性）。

补充规则：STA 只输出 setup（无 hold 报告）时，HIGH 降级为 MODERATE。零分母条件一律 NOT_APPLICABLE，不做除零或假满分。

## 7. 诊断与干预假设

诊断是**对观测的确定性分类**（对当前指标确定成立）；干预永远只是**假设**（correlates with，不承诺因果），每条带 `validation_procedure` 要求试跑验证。所有文案使用非因果措辞（"margin was consumed across placement"，不写 "placement caused"）。

同一优先级内按下表的严重度排序（见 §11）。

| 诊断类型 | diagnosis_id | 触发 | 严重度 |
|---|---|---|---|
| 签核门禁违规 | `diag.signoff.<gate_id>` | 对应门禁 failed | 阻断 0.80 + 0.20·µ，建议 0.50 + 0.25·µ（µ 为归一化违规幅度） |
| 质量瓶颈 | `diag.quality.<dimension>` | 维度分 < 80 | min(0.79, (100 − Q_d)/100) |
| 时序过约束 | `diag.timing.over_provisioned` | WS > 0.20·T_clk | (WS − τ_over)/(T_clk − τ_over) |
| 布局拥塞 | `diag.place.congestion` | 布线前 S_cong > 0.25，布线后 S_cong > 0.15 | min(1, S_cong) |
| 布线拥塞 | `diag.route.congestion` | `route_la_total_overflow > 0` 或 `route_dr_total_violation_count > 0` | 0.79 |

µ 的归一基准：建立时间裕量取 `|WS| / (0.20 · T_clk)`，保持时间裕量取 `|WS_hold| / 0.20 ns`（与时钟周期无关）；DRC count/100；LVS count/50；Harden missing/3；NVP 无端点总数数据，任意违规取满带（evidence-limited，已知限制）。

示例干预与公开参数旋钮（`parameter_knob` 字段）：互连瓶颈 → `route.bottom_layer` / `route.top_layer` 或 `place.route_area_adjust_stop_ratio`（需试跑重布线验证）；面积 → floorplan 利用率目标；鲁棒性 → cts 平衡与多 corner skew 目标。这些仍是待验证假设；`route.dr_search_depth` 不是公开的 `ecc param` 键。

每个 DRV 门禁的违规幅度取 clip(违规数 / max(20, 0.01·布线网络数))，网络数未知时分母取 20。非负 hold 裕量小于 0.03 ns（默认值）、漏电占总功耗超过 40%、IR 压降超过 5% 时分别触发 WATCH 诊断。相同的干预建议去重后输出。EMIR 清单项 `qor.emir.ir_drop` 和 `qor.emir.em_clean` 均采用 `policy="warn"`。EMIR 步骤成功后，电压偏差超过 5% 或已评估的 EM 违规数为正时触发警告，缺少测量时该项标记为不可用。

## 8. 用户可配置参数

QoR 读取工作区参数（`<workspace>/home/params.toml` 的 `[params]` 表，flat snake_case）：

| 参数 | 取值 | 作用 | 缺省 |
|---|---|---|---|
| `qor_profile` | `balanced` / `timing_critical` / `low_power` / `area_optimized` | 总分权重档案（§4.2） | `balanced` |
| `qor_power_budget_w` | 正数，单位**瓦**（如 `0.5`） | 申报功耗预算，激活 Q_P（§3.4） | 基线回退见 §3.4 |
| `qor_power_baseline_w` | 正数，单位瓦 | 缺预算时的可选功耗参考 | 未声明 |
| `qor_calibration_preset` | `default` / `ics55_9t` / `aggressive` / `conservative` | 阈值预设，记录到 `calibration_preset` | `default` |
| `qor_agent_priors_path` | 文件路径（或环境变量 `ECC_AGENT_PRIORS_PATH`） | 加载 Schema v1 `agent_priors.json` 经验先验校准叠加层 | 内置 ICS55 9T 常量 |
| `frequency_max` | 正数，MHz | 目标频率 → T_clk = 1000/frequency_max，Q_T/Q_R 及 guardband 的基准 | 综合已有参数（见 [配置参考](ecc-config-ref.cn.md)） |

通过 CLI 设置两个公开的评分参数。

```bash
ecc param set qor.profile timing_critical --workspace trial
ecc param set qor.power_budget_w 0.5 --workspace trial
```

- 非法值（未知 profile、非正预算）不报错中断：降级为默认并写入报告的 `CONFIG WARNING` 行与 `config_warnings` 字段。
- 物理范围之外的指标输入（如 `core_utilization` 不在 `(0, 1]`、计数/面积/线长为负）会被丢弃：该指标变为 UNKNOWN（不参与评分）并生成 `CONFIG WARNING`。
- 若单步 `qor_metrics.json` 对同一指标 id 给出两条数值不同的记录，该指标判为 UNKNOWN（对应门禁不通过验证）并写入 `config_warnings`；数值相同的重复记录则接受。各步 runner（`QorMetrics`）对单指标采用同一规则。
- `qor_profile` / `qor_power_budget_w` 已纳入 `ecc param` 参数表（`qor.profile`、`qor.power_budget_w`；仅用于分析，设置后不作废任何步骤）。预算为 0 时功耗不计分。只有未设置预算时才回退到基线。
- 可选的校准预设用于选择阈值组，profile 单独决定维度权重。

## 9. 数据来源与指标目录

### 9.1 引擎读什么

| 来源 | 路径 | 用途 |
|---|---|---|
| 逐步指标 | `<step_dir>/analysis/qor_metrics.json`（schema_version 3，由各步骤产出，**保持不变**） | 指标值与溯源 |
| 逐 corner 时序 | `NN_sta_ecc/feature/<corner>/Cworst/qor_summary.json` | 有符号 setup/hold WS、TNS、NVP；PVT 离散度 |
| 功耗 | `NN_power_analysis_ecc/feature/power_analysis.step.json`（读取 `power_summary`；兼容回退 `power_summary.json`，再回退 `NN_synthesis_yosys/feature/post_synthesis/power_summary.json`） | P_total |
| 步骤状态 | `home/flow.json` | 只有状态为 `Success` 的步骤参与分析（invalidation 后的陈旧产物不计分） |
| 参数 | `home/params.toml` | profile / 预算 / 频率 |

同一指标 id 被多步产出时按 `project_role` 优选（final > gate > trend），同优先级后写者胜。

### 9.2 引擎消费的指标目录

下列 ID 是工作区评分引擎可读取的输入，其中有些是兼容字段。当前步骤报告的实际输出、单位和适用条件见 [逐步骤指标参考](ecc-step-metrics.cn.md)。例如，评分引擎能读取 `cts_inverter_count`，当前 CTS 并不单独发布该指标。查询最差 setup 角时看 `sta_setup_wns` 记录的 `corner`。

综合：`synthesis_cell_area`、`synthesis_cell_count`、`synthesis_wire_count`；
布图：`die_area`、`core_area`、`core_utilization`；
布局：`place_hpwl`、`place_grwl`、`place_flute_wirelength`、`place_congestion_egr_overflow_max/total`、`place_rudy_utilization_max`、`place_lutrudy_utilization_max`；
CTS：`cts_buffer_count`、`cts_inverter_count`、`clock_path_max_buffer/min_buffer`、`clock_wirelength`；
布线：`route_wirelength`、`route_via_count`；
RCX：`rcx_spef_file_count`、`rcx_expected/missing_corner_count`、`rcx_spef_parse_failure_count`、`rcx_worst_total/coupling_capacitance_ff`；
STA：`sta_setup/hold_wns`（有符号 WS）、`sta_setup/hold_tns`、`sta_setup/hold_violation_count`、`sta_max_transition/max_capacitance/max_fanout_violation_count`、`sta_frequency_mhz`、`sta_corner_count`、`sta_expected/missing_corner_count`、`sta_worst_setup_corner`；
功耗分析：`power_analysis_internal_uw`、`power_analysis_switching_uw`、`power_analysis_dynamic_uw`、`power_analysis_leakage_uw`（旧 workspace 的 `synthesis_power_*` 产物仍可兼容读取）；
签核：`drc_count`、`lvs_count`、`harden_artifact_missing_count`。

### 9.3 派生特征目录

| 特征 | 公式 | 认识论分类 |
|---|---|---|
| F_SYN_LEAK_FRAC | P_leak / (P_dyn + P_leak) | EXACT_TRANSFORMATION |
| F_PWR_LEAK_FRAC | power_analysis 的 P_leak / (P_dyn + P_leak) | EXACT_TRANSFORMATION |
| F_PLAN_DENSITY | synthesis_cell_area / core_area | DERIVED_ENGINEERING |
| F_PL_I_PLACE | GRWL / HPWL | DERIVED_ENGINEERING |
| F_PL_CONG_CONC | EGR_max / EGR_total | DERIVED_ENGINEERING |
| F_CTS_BUF_IMBAL | (B_max−B_min) / B_max | DERIVED_ENGINEERING |
| F_RT_I_ROUTE | RWL / GRWL | DERIVED_ENGINEERING（需 MAPPED 兼容） |
| F_RT_I_TOTAL | RWL / HPWL | DERIVED_ENGINEERING（需 MAPPED 兼容） |
| F_RT_VIA_DENSITY | via_count / RWL | DERIVED_ENGINEERING |
| F_RCX_CPL_FRAC | C_cpl / C_tot | DERIVED_ENGINEERING |
| F_STA_HEADROOM | WS / T_clk | DERIVED_ENGINEERING |
| F_STA_FREQ_MARGIN | (F_max − F_target) / F_target | DERIVED_ENGINEERING（仅诊断） |
| F_STA_PVT_SETUP/HOLD/MAX_DISP | 各 corner WS 极差 / T_clk | EMPIRICAL_STATISTICAL |
| F_STA_PVT_SETUP_SPREAD | (max WS − min WS) / (T − min WS) | DERIVED_ENGINEERING |
| F_STA_PVT_HOLD_SPREAD | max hold WS − min hold WS (ns) | DERIVED_ENGINEERING |
| F_RT_I_SIGNAL | 信号布线长度 / 布局 HPWL（§3.2） | DERIVED_ENGINEERING |
| F_RT_VIA_PER_PIN | 过孔数 / 引脚数 | DERIVED_ENGINEERING |
| S_CONG | 核心区溢出范围、总量、衰减后峰值与 RUDY 的最大值（§3.2） | CALIBRATED_HEURISTIC |

可通过特征记录中的原始指标和工件 selector 追溯诊断依据。

### 9.4 步骤证据与展示契约

QoR 相关文件分工如下，GUI 只消费 ECC 已经得出的结论，不重新解释或重算门禁。

| 文件 | 生产者 / 版本 | 用途与权威边界 |
|---|---|---|
| `<step_dir>/analysis/qor_metrics.json` | 各步骤；schema 3 | 原始指标记录、单位和 provenance。步骤分析必需。 |
| `<step_dir>/analysis/qor_summary.json` | 各步骤；**schema 4**（当前写入版本） | 步骤级 QoR 结论：`analysis_revision`、`analysis_status`（`valid` / `incomplete`）、`quality_status`（`pass` / `blocked` / `incomplete`）、`gates[]`、`missing_metrics[]`。步骤分析必需。 |
| `<step_dir>/analysis/qor_hotspots.json` | 各步骤；schema 3 | 可选的热点索引；缺失不表示步骤失败。 |
| `<workspace>/home/qor_report.json` | ECC QoR 引擎；schema 3，`scoring_engine: "qor-v4"` | 工作区评分与feasibility gate 的**唯一权威**。GUI 不重新计分。 |
| `NN_sta_ecc/feature/<corner>/<view>/qor_summary.json` | STA 时序工具；timing schema 1 形状 | 逐 corner setup/hold 原始摘要，供 workspace QoR 归约；文件名与步骤级 `analysis/qor_summary.json` 相同但契约不同。 |
| `NN_sta_ecc/analysis/sta_timing_issues.json` | STA；schema 1 | STA 步骤分析的必需证据，用于展示 timing issue 明细。 |
| `<workspace>/home/checklist.json` | signoff checklist；schema 3 | 工作区签核检查的聚合权威。`requirements_status` 区分 `none`（没有要求）与 `present`（有要求）；`status` 为 `ready` / `attention` / `blocked`。 |
| `<step_dir>/checklist.json` | 步骤完成时刷新；schema 3 | 该步骤的证据快照。聚合时优先使用它，只有快照缺失时才从 `qor_summary.json` 回填 QoR gate 项。 |
| `<workspace>/home/flow.json` | flow 引擎 | 只保存 compact `checklist_status`：`status`、`blocked`、`failed_items`、`summary`、`requirements_status`、`revision`、`updated_at`、`source`。不再复制完整 checklist items。 只有成功的步骤其 `status` 才会是 `passed`；失败或被取消的步骤，清单就绪时为 `unknown`，有项被拦下时为 `blocked`。 |

`analysis_status` 与 `quality_status` 表达不同事实，不能合并：

- `analysis_status: incomplete` 表示覆盖率不完整，例如缺少非关键指标；不等于质量失败。
- `quality_status: blocked` 表示当前 gate 明确失败；`incomplete` 表示 gate 因证据不可用而无法判定。
- `gates[].state` 只使用 `pass` / `failed` / `unavailable`；旧 schema 3 的 `status` / `hard_gates` 仅作兼容读取。

Engineering Snapshot v7 的 artifact index 为每个分析文件携带 `required` 标志；GUI 按该标志决定缺失是否导致步骤 `incomplete`。QoR metrics/summary、STA timing issues 为必需，hotspot 索引为可选。对没有 QoR 工件、只发布 checklist/report 的步骤，Antenna Check 与 EMIR 是 advisory，Post-route LEC 是 required evidence。

## 10. JSON 报告契约（home/qor_report.json）

### 10.1 结构（节选，真实字段名）

```json
{
  "schema_version": 3,
  "scoring_engine": "qor-v4",
  "calibration_preset": "default",
  "design": "gcd",
  "workspace": "/home/user/ecc-demo/gcd/ws_0001",
  "timestamp": "2026-09-09T12:34:56.789012+00:00",
  "profile": "balanced",
  "tclk_ns": 20.0,
  "feasibility": {
    "status": "PASS",
    "gates": [
      {"id": "GATE_DRC", "stage": "DRC", "state": "passed",
       "predicate": "drc_count == 0", "blocks_tapeout": true,
       "metrics": ["drc_count"], "availability": null, "timing_slack": null},
      {"id": "GATE_SETUP_SLACK", "stage": "STA", "state": "passed",
       "predicate": "sta_setup_wns >= 0.0", "blocks_tapeout": true,
       "metrics": ["sta_setup_wns"], "availability": null,
       "timing_slack": {"ws_ns": 16.622, "wns_ns": 0.0, "tns_ns": 0.0,
                        "nvp": 0, "worst_corner": null}}
    ]
  },
  "evidence": {"index": 100.0, "state": "HIGH",
               "integrity": 1.0, "coverage": 1.0, "consistency": 1.0},
  "qor_record": {
    "timing":       {"key": "timing",       "value": 100.0, "state": "OPPORTUNITY", "features": ["…F_STA_HEADROOM 记录…"]},
    "interconnect": {"key": "interconnect", "value": 100.0, "state": "PASS",        "features": ["…"]},
    "area":         {"key": "area",         "value": 100.0, "state": "PASS",        "features": ["…F_PLAN_DENSITY…"]},
    "power":        {"key": "power",        "value": null,  "state": "UNKNOWN",     "features": ["…F_PWR_LEAK_FRAC…"]},
    "robustness":   {"key": "robustness",   "value": 50.0,  "state": "FAIL",        "features": ["…"]}
  },
  "scalar_summary": {"score": 82.94, "status": "YELLOW", "profile": "balanced", "coverage": 0.85, "band_provisional": true,
                     "weights": {"timing": 0.30, "interconnect": 0.25, "area": 0.15,
                                 "power": 0.15, "robustness": 0.15}},
  "diagnoses": ["…§7 结构的诊断记录…"],
  "inflation": {"i_place": 1.2127, "i_route": null, "i_total": null,
                "congestion_severity": 0.0, "compatibility_status": "INCOMPATIBLE"},
  "power": {"total_uw": null, "budget_uw": null, "source_path": null,
            "source_kind": null, "corner": null},
  "flow_steps": {"synthesis": "Success", "post_floorplan": "Success", "placement": "Success",
                 "cts": "Success", "routing": "Success", "drc": "Success",
                 "lvs": "Success", "rcx": "Success", "sta": "Success",
                 "harden": "Success"},
  "config_warnings": []
}
```

字段速查：`feasibility`（门禁）、`evidence`（证据）、`qor_record`（五维 + 特征明细）、`scalar_summary`（总分/状态/权重）、`diagnoses`（诊断 + 干预）、`inflation`（膨胀分解与兼容状态）、`power`（功耗观测与来源）、`flow_steps`（写报告时的步骤状态快照）、`config_warnings`（参数降级告警）。

| 工作区报告 | Snapshot 扩展（schemaVersion 1） | 含义 |
|---|---|---|
| `scalar_summary.score`、`.status` | `score`、`scalarStatus` | 受可行性门禁约束的最终评分 |
| `interim_summary.score`、`.status` | `interimScore`、`interimStatus` | 签核尚未验证且至少有一个可评估维度时，可选的进度分与状态 |
| `calibration_preset` | `calibrationPreset` | 该次运行使用的可选阈值预设 |

### 10.2 ECOS Studio 的消费方式（硬切语义）

- Studio **不重复计分**：评分/状态/门禁只认 `home/qor_report.json`（校验 `schema_version: 3` 及受支持的评分引擎，见 §11）。
- Engineering Snapshot 同样遵守：其 `qorAssessment` 节只承载数据（校验后的指标记录 + Success 步摘要），分数只经同一次工作区评分投影到 `qorSnapshotExtension`。旧 Snapshot 打分器（`engine/qor_scoring.py`）已删除。
- **陈旧检测**：报告内 `flow_steps` 快照与当前 `home/flow.json` 不一致（如手改/重跑后报告未刷新）→ 视同无报告，一律 **NOT_RATED**——宁可缺分，不可错分。重跑任意一步即恢复。
- 逐步指标明细、跨 workspace 指标对比、趋势与回归检测仍读各步 `qor_metrics.json`，仅作数据展示，不产生分数。

## 11. QoR V5 增量契约

工作区报告保留 `schema_version: 3` 和 `scoring_engine: "qor-v4"`。读取端接受 `qor-v3` 和 `qor-v4`。V5 新增字段均为可选。快照 `qorSnapshotExtension` 仍使用 `schemaVersion: 1`。比较前请核对权重、阈值预设和先验是否一致。

### 11.1 分诊与证据

- 阻断门禁失败时，`feasibility.status` 仍为 `PHYSICAL_FAIL`，最终分数为 0。仅时序失败时 `feasibility.verdict` 为 `TIMING_FAIL`。`failure_domain` 取 `none`、`timing_only`、`physical_only`、`physical_and_timing` 或 `artifacts_only`。`closure_gap` 汇总待修复的违例。有可评估维度时，`quality_potential_summary` 展示被阻断时的质量潜力。进度分 `interim_summary` 与等级上限见 §4。
- `default` 和 `ics55_9t` 使用 §3 的 ICS55 9T 阈值。合成或探索性 EMIR、供电功率覆盖率低于 95% 时，IR 仅供参考，鲁棒性评分对其余有效项重新归一化。`qor_agent_priors_path` 或 `ECC_AGENT_PRIORS_PATH` 指定的相对路径以工作区为基准。仅指纹匹配为 `exact` 或 `compatible` 时启用外部先验，来源见 `priors_source`。
- 预算和基线都缺失时功耗为 UNKNOWN。数据足够时，`power.normalized_uw_per_mhz_kgate` 将总功耗（µW）除以目标频率（MHz）和以千为单位的综合单元数。`power.advisory_band` 仅供参考。
- `critical_path_anatomy` 默认剖析最差 Setup 路径，仅 Hold 失败时切换至最差 Hold 路径。单元和网络延迟占比均以 0–100 百分数表示。`stage_trajectory` 记录各阶段变化。布线前的 `WATCH` 仅提示风险，`pre_route_early_warning.automatic_stop` 为 `false`。历史 `PRUNE` 也不授权自动终止。一旦布线成功或已有布线后证据，`pre_route_early_warning` 返回 `triggered=false`、严重度 `NONE` 和空原因列表。将 setup 失败归因于拥塞前，先核对实际布线违规、分层溢出、线长膨胀和 DRC/LVS。

### 11.2 优先级、处方与对比

诊断先按 `priority_tier` 排序，同级按严重度降序，再按诊断 ID 排序。裕量与对应 NVP 门禁同时失败时合并诊断。优先级依次为 P0 面积不可行或早期布局失败，P1 物理缺陷（DRC、LVS、天线、LEC、交付缺件或布线拥塞），P2 hold，P3 **阻断性**电气违例，P4 setup 或频率不足，P5 建议性 DRV 及面积、功耗、鲁棒性优化，P6 裕量过大。当前转换时间、电容和扇出门禁均为建议性。调整尺寸后应复查扇出、setup 和 hold。

Setup 假设包括 I/O 约束、拥塞、hold 修复开销、转换时间、逻辑深度和其他时序不足。遇到 `setup.io_constraints`，按接口规范核对时钟与外部延迟预算，保持约定约束不变并复查 STA。此项不生成参数补丁和重跑命令。

试验前先核查 `prescriptions` 及其限制条件。同时有参数补丁和重跑步骤时，设置 `PROJECT`、`WORKSPACE` 和新的 `CANDIDATE`。生成的命令从指定步骤派生工作区，在候选上执行 `ecc param apply --set`，再执行 `ecc run --resume`。续跑时不能使用仅限创建时的 `ecc run --set`。

`ecc report qor --compare BASELINE --json` 接受工作区名称或路径，默认不写文件。去掉 `--json` 可将对比结果附在默认文本报告中。首条 JSON 记录含 `qor`、`compare_verdict` 和 `delta`，包括可行性、最终分与潜力分、各维度和指标差值（当前减基线）、改善与退化项。任一侧缺测时差值为 null。

## 12. 排查评分问题

- 显示 NOT_RATED 时，检查报告是否陈旧、可行性门禁是否已验证（§5），以及是否至少有一个已测维度。重跑对应步骤可刷新证据。
- 状态色低于预期时，先检查最低分维度和覆盖率，再检查加权平均（§4）。
- 功耗分未知时，检查总功耗、预算和可选的基线（§3.4）。

## 13. 自动化实验与证据边界

本节面向自动化代理（agent）和批量实验，约束 QoR 优化的记录与比较行为。

做 QoR 优化时，baseline、每个候选和最终复验的结果要各自保留，并同时记录原始指标、兼容性状态、工具/PDK 版本、参数覆盖（override）、seed、资源消耗和停止原因。指标缺失、状态为 `UNKNOWN` 或 `NOT_RATED`、以及口径不一致的结果，一律不能填 0；也不许靠删 corner、放宽约束、降频率或跳过验证来抬高分数。最终选出的 winner 配置必须带上创建时的 `--set` 覆盖，并在一个全新的 workspace 里完整复验一遍。

QoR 分数、可行性门禁（feasibility gate）、证据完整度（evidence completeness）、导出就绪（export readiness），是四个互相独立的结论。`signoff inspect` 报出的阻塞项比分数更优先；可导出（export-ready）不等于通过代工厂的 tapeout signoff。功耗数据缺失时，要如实标为未知并写明原因，不能用静态估算值或其他 corner 下的数值冒充可比较的结果。
