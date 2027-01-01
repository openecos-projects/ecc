# ECC 逐步骤指标参考

按 [RTL 到 GDS 主流程](../../chipcompiler/rtl2gds/builder.py) 的 22 个候选步骤查找指标。本文序号仅表示流程顺序。裁剪流程、无时钟模式、跳过步骤和插入的 `lec@<step>` 都会改变工作区的实际序号。先查 `home/flow.json` 的 `steps[].name`、`state` 和 `directory`，再打开对应目录。无时钟模式会跳过第 5、7、8、9 和 11 节对应的步骤。

## 从结果追到原始数据

以下命令从项目的上级目录运行，示例项目为 `gcd`。用实际项目、工作区和步骤名替换示例值。`ecc report step` 只读已有产物。

```bash
ecc report step --project gcd --workspace default --plain
ecc report step placement --project gcd --workspace default --section analysis --json
ecc report step routing --project gcd --workspace default --section feature --plain
ecc report step sta --project gcd --workspace default --section checklist --plain
```

1. 检查步骤是否成功。失败或失效的运行可能留下旧文件。没有测量、缺文件、无效数据或不适用时，指标可能缺失或为 `null`。只有真实测得的 0 才按零解读。
2. 在步骤目录的 `analysis/qor_metrics.json` 中按 `metrics[].id` 查 `value`、`unit`、`corner` 和 `rating`。用 `source.path` 相对步骤目录定位文件，按 `source.selector` 取字段，再查看 `aggregation`、`scale_to_um` 等换算信息。下文的 DB、步骤文件和布局图分别指 `feature/<step>.db.json`、`feature/<step>.step.json` 和 `feature/placement.map.json`。
3. `analysis_group` 以 `_phase_results` 结尾的记录仅跟踪趋势，不直接计分或设门禁。相同事实可能另有门禁指标。明细在 `details[]`，其中 `phase_table` 最多展示 32 行。查 `summary.total`、`summary.truncated` 和 `feature_source`，原始摘要本身也可能有限长。
4. 在 `analysis/qor_summary.json` 查 `missing_metrics`、`quality_status` 和 `gates`，在 `checklist.json` 查检查结论。项目评分见工作区 `home/qor_report.json`。LEC 单独判定，见第 17 节。详见 [QoR 参考手册](ecc-qor-ref.cn.md) 和 [命令指南](ecc-user-guide.cn.md)。

## 多个步骤共用的指标

下表按数据可用性输出。长度用 µm，面积用 µm²，数量用 count，布尔值用 1 和 0。`ratio` 乘 100 才是百分数，`%` 字段已是百分数。Die 和 Core 利用率、有效标准单元利用率（有效布局密度）以及两项物理占用率都用 `ratio`。使用同一步的 DB。比较两个工作区前先核对设计输入、工艺库、约束、分析角和活动条件。

| 指标 ID | 含义与判读 |
|---|---|
| `runtime_seconds`<br>`peak_memory_mb` | 步骤文件 `run` 记录的耗时（s）和峰值内存（MB）。 |
| `die_area`<br>`core_area`<br>`die_width`<br>`die_height` | Die 轮廓面积、Core 与 Die 相交的面积、Die 包围盒宽和高。非矩形 Die 不能用宽乘高代替面积。 |
| `die_utilization`<br>`core_utilization` | DB 的 `die_usage`、`core_usage`。参与利用率统计的逻辑单元和宏的主单元面积之和，分别除以 Die 和 Core 面积。排除物理专用实例、I/O 焊盘和填充等。与规划目标分开读。 |
| `effective_std_cell_utilization` | DB 的 `std_cell_utilization`。标准单元需求面积除以可用行面积。需求包含尚未放置的逻辑标准单元。宏位置未知或可用面积不为正时不可用。 |
| `die_physical_occupancy`<br>`core_physical_occupancy` | 所有已放置、固定或 COVER 实例的足迹并集分别裁到 Die、Core 后除以对应面积。包括焊盘和填充，重叠只算一次，禁布区和 Halo 本身不算占用。 |
| `instance_count`<br>`instance_area`<br>`net_count`<br>`io_pin_count` | DB 的实例数、实例总面积、网络数和 I/O 引脚数。实例面积可能含物理单元和重叠，不能直接作利用率分子。 |
| `macro_count`<br>`macro_area`<br>`std_cell_count`<br>`std_cell_area`<br>`clock_count`<br>`clock_area`<br>`io_pad_count`<br>`io_pad_area` | DB 的 `Instances` 中宏、逻辑、时钟实例和 I/O 焊盘各组的数量及面积。分组可能重叠。`clock_count` 统计实例，第 9 节的 `cts_clock_count` 统计时钟。 |

**行与几何。** `row_area` 对 Core 内行站点取并集。`usable_row_area` 再扣除硬禁布区、宏本体及硬 Halo、固定的非逻辑实例（可移除的核心填充单元除外）。软禁布和部分禁布不扣。`overlap_excess_area` 为已放置足迹面积总和减并集面积，三重覆盖的部分会多计两份。`outside_die_area` 为并集落在 Die 外的面积。

**动作与结果。** 第 5、7、8、10、11 节的动作来自步骤文件 `/actions`。ECC 按同一设计、同一 DBU 的输入和输出 DEF 中的实例名匹配。新增、移除分别按两侧独有的名称计数。更换主单元只统计同名实例。固定实例变动比较输入为 FIXED 或 COVER 的匹配实例的状态、坐标和朝向。DEF 缺失或解析不完整时检查 `reason`。优化器接受的动作数和最终 DEF 差量可能不同。

## 1. `synthesis` · Yosys

先看 `feature/synthesis_stat.json` 的 `design`，建立映射后规模基线。缺少面积时检查库映射和统计字段。综合后功耗字段兼容已有摘要，常规综合未必产生这些记录。

| 指标 ID | 含义与判读 |
|---|---|
| `synthesis_cell_count`<br>`synthesis_cell_area`<br>`synthesis_wire_count`<br>`synthesis_port_count` | 分别来自 `num_cells`、`area`、`num_wires`、`num_port_bits`。端口按位数计，连线数不代表布线长度。面积按库统计，报告标为 µm²。 |
| `synthesis_power_internal_uw`<br>`synthesis_power_switching_uw`<br>`synthesis_power_dynamic_uw`<br>`synthesis_power_leakage_uw` | 若有 `feature/post_synthesis/power_summary.json`，可得到内部、开关、动态和漏电功耗（µW）。没有布线后寄生信息时只作早期估计。 |

## 2. `pre_floorplan` · ECC

先看初始核心尺寸和行容量，再检查尚未定位的对象。

| 指标 ID | 含义与判读 |
|---|---|
| `pre_floorplan_core_bounding_width`<br>`pre_floorplan_core_bounding_height`<br>`pre_floorplan_unplaced_macros` | DB 核心包围盒宽、高以及尚未放置的宏数量。宏未定位会影响容量计算。 |
| `pre_floorplan_row_area`<br>`pre_floorplan_usable_row_area`<br>`pre_floorplan_std_cell_demand_area`<br>`pre_floorplan_unplaced_io_pins` | DB 行面积、可用行面积、标准单元需求面积和未放置 I/O 引脚数。检查需求是否超过容量。 |

## 3. `macro_placement` · DreamPlace

检查宏是否全部放入核心，并区分本体重叠和间距冲突。

| 指标 ID | 含义与判读 |
|---|---|
| `macro_placement_placed_macros`<br>`macro_placement_unplaced_macros` | DB 中已放置和未放置的宏数量。没有已放置宏时，其余三项几何诊断省略。 |
| `macro_placement_macro_overlap_pairs`<br>`macro_placement_macro_halo_conflicts`<br>`macro_placement_macro_outside_core_area` | 宏本体重叠对数、本体不重叠但侵入对方硬 Halo 的对数、宏并集越出 Core 的面积。仅边界接触或仅 Halo 互叠不计冲突。 |

## 4. `post_floorplan` · ECC

宏和引脚安排后重新核对容量，比较第 2 节的需求和第 3 节的冲突数。

| 指标 ID | 含义与判读 |
|---|---|
| `post_floorplan_row_area`<br>`post_floorplan_usable_row_area`<br>`post_floorplan_std_cell_demand_area`<br>`post_floorplan_unplaced_io_pins` | DB 行面积、可用行面积、标准单元需求面积和未放置 I/O 引脚数。检查需求是否超过容量。 |
| `post_floorplan_placed_macros`<br>`post_floorplan_unplaced_macros` | DB 中已放置和未放置的宏数量。没有已放置宏时，其余三项几何诊断省略。 |
| `post_floorplan_macro_overlap_pairs`<br>`post_floorplan_macro_halo_conflicts`<br>`post_floorplan_macro_outside_core_area` | 宏本体重叠对数、本体不重叠但侵入对方硬 Halo 的对数、宏并集越出 Core 的面积。仅边界接触或仅 Halo 互叠不计冲突。 |

## 5. `preplace` · Sizer

用 DEF 差量检查布局前优化改动了哪些实例。只有动作计数时无法判断时序收益。

| 指标 ID | 含义与判读 |
|---|---|
| `preplace_matched_instances`<br>`preplace_added_instances`<br>`preplace_removed_instances`<br>`preplace_changed_masters`<br>`preplace_fixed_placement_changes` | 依次为匹配、新增、移除、换主单元、固定位置或状态变化的实例数。优先排查意外移除和固定实例变化。 |
| `preplace_sizer_before_slew_violating_pins`<br>`preplace_sizer_after_slew_violating_pins` | 若本次 Sizer 更新了转换时间报告，按 `/sizer` 读取优化前后的违规引脚数。此步骤不采集 hold 缓冲器插入数。 |

## 6. `placement` · DreamPlace

从布局图的 `Wirelength` 和 `Congestion` 读取估算结果，与本步 DB 的几何检查一起看。

| 指标 ID | 含义与判读 |
|---|---|
| `place_hpwl`<br>`place_grwl`<br>`place_flute_wirelength` | 半周长、全局布线估算和 FLUTE 估算线长。按同一阶段 DBU 换算，例如 20,000 DBU ÷ 2,000 DBU/µm = 10 µm。 |
| `place_congestion_egr_overflow_total`<br>`place_congestion_egr_overflow_max` | 早期全局布线溢出总量和峰值，来自 `overflow.total.union`、`overflow.max.union`。总量下降但峰值仍高时检查局部拥塞。 |
| `place_rudy_utilization_max`<br>`place_lutrudy_utilization_max` | RUDY 和 LUT-RUDY 的 `max.union` 需求利用率峰值（ratio）。可超过 1。可查 `place_map_metrics`。 |
| `placement_unplaced_std_cells`<br>`placement_overlap_excess_area`<br>`placement_outside_die_area` | DB 未放置标准单元数、重叠多计面积、Die 外面积。非零时检查对应位置和下游合法化结果。 |

布局图 `unit=um` 直接使用。`unit=dbu` 或旧图省略单位时优先用图中的 `dbu_per_micron`，缺字段才回退到同一步的 `Design Layout.design_dbu`。比例无效、缺失或冲突时不推测。

## 7. `diff_opt` · DreamPlace

默认跳过。查看 `data/diff_opt/diff_opt_summary.json` 的终态和步骤文件的 `/actions`。

| 指标 ID | 含义与判读 |
|---|---|
| `diff_opt_terminal_legal`<br>`diff_opt_buffer_commit_skipped` | 终态合法、跳过缓冲提交的标志。跳过时不推断请求数或接受数为零。缺少标志不等于 false。 |
| `diff_opt_buffer_actions_requested`<br>`diff_opt_buffer_actions_accepted` | 终态成功、`legal=true`、提交状态为 `accepted` 时报告请求和接受的动作数。两项必须为非负整数，接受数不能超过请求数。 |
| `diff_opt_matched_instances`<br>`diff_opt_added_instances`<br>`diff_opt_removed_instances`<br>`diff_opt_changed_masters`<br>`diff_opt_fixed_placement_changes` | 依次为匹配、新增、移除、换主单元、固定位置或状态变化的实例数。优先排查意外移除和固定实例变化。 |

## 8. `diff_sizing` · DreamPlace

结合 `data/diff_sizing/diff_sizing_summary.json` 的 `sizing_commit` 与最终 DEF 检查尺寸调整。

| 指标 ID | 含义与判读 |
|---|---|
| `diff_sizing_requested_count`<br>`diff_sizing_accepted_count` | 成功提交时请求和接受的尺寸调整数。接受数不得超过请求数。 |
| `diff_sizing_matched_instances`<br>`diff_sizing_added_instances`<br>`diff_sizing_removed_instances`<br>`diff_sizing_changed_masters`<br>`diff_sizing_fixed_placement_changes` | 依次为匹配、新增、移除、换主单元、固定位置或状态变化的实例数。优先排查意外移除和固定实例变化。 |

## 9. `cts` · ECC

读取步骤文件的 `/cts`。只有 `timing_quality.availability=available` 时才提供偏斜、延迟、时钟数、未达标数和分时钟表。分时钟表 `cts_clocks` 给出时钟名、负载端数、目标及优化前后偏斜、最大插入延迟和达标状态。

| 指标 ID | 含义与判读 |
|---|---|
| `cts_buffer_count`<br>`cts_buffer_area`<br>`clock_path_max_buffer`<br>`clock_path_min_buffer`<br>`cts_clock_tree_max_level` | 缓冲器数量与面积、时钟路径最多和最少缓冲级数、树的最大层级。路径缓冲数之差只能提示结构不均衡。 |
| `clock_wirelength`<br>`cts_clock_wirelength_max` | 时钟总线长和最大线长，从本步 DBU 换算为 µm。 |
| `cts_worst_optimized_skew_ns`<br>`cts_worst_max_insertion_latency_ns` | 各时钟中最差的优化后偏斜和最大插入延迟（ns）。 |
| `cts_clock_count`<br>`cts_target_unmet_count`<br>`cts_skew_target_unmet_count` | 参与时钟质量统计的时钟数、未达标时钟数及其已有 QoR 指标。后两项同源，不相加。 |

## 10. `legalization` · DreamPlace

同时看剩余几何问题和移动代价。面积检查无法证明站点对齐、朝向或全部工艺规则合法。

| 指标 ID | 含义与判读 |
|---|---|
| `legalization_unplaced_std_cells`<br>`legalization_overlap_excess_area`<br>`legalization_outside_die_area` | DB 未放置标准单元数、重叠多计面积、Die 外面积。非零时检查对应位置和下游合法化结果。 |
| `legalization_std_cell_blocked_area`<br>`legalization_std_cell_outside_core_area`<br>`legalization_std_cell_off_row_area`<br>`legalization_unplaced_macros` | 标准单元与核心内受阻区域的交集面积、核心外面积、核心内行站点以外的面积，以及未放置宏数量。受阻区域包括硬禁布区、宏本体及硬 Halo、固定的非逻辑实例（可移除的核心填充单元除外）。各面积按并集计算，可能互相重叠。 |
| `legalization_displacement_samples`<br>`legalization_displacement_p95_um`<br>`legalization_displacement_max_um` | 两份 DEF 均为 PLACED 的同名实例数、曼哈顿位移 P95 和最大值。按坐标差绝对值之和换算为 µm。升序取第 ⌈0.95 × 样本数⌉ 个，零样本不报告距离。 |
| `legalization_matched_instances`<br>`legalization_added_instances`<br>`legalization_removed_instances`<br>`legalization_changed_masters`<br>`legalization_fixed_placement_changes` | 依次为匹配、新增、移除、换主单元、固定位置或状态变化的实例数。优先排查意外移除和固定实例变化。 |

## 11. `timing_optimization` · Sizer

先看优化器修复，再查最终合法化结果。判断时序改善需要相同约束和分析角的 STA。

| 指标 ID | 含义与判读 |
|---|---|
| `timing_optimization_sizer_before_slew_violating_pins`<br>`timing_optimization_sizer_after_slew_violating_pins`<br>`timing_optimization_sizer_hold_buffers_inserted` | 步骤文件 `/sizer`。优化前后违反最大转换时间的引脚数、明确报告插入的 hold 缓冲器数。取自最终合法化前的 Sizer 报告和本次日志，缺少可核实记录时省略。 |
| `timing_optimization_matched_instances`<br>`timing_optimization_added_instances`<br>`timing_optimization_removed_instances`<br>`timing_optimization_changed_masters`<br>`timing_optimization_fixed_placement_changes` | 依次为匹配、新增、移除、换主单元、固定位置或状态变化的实例数。优先排查意外移除和固定实例变化。 |
| `timing_optimization_unplaced_std_cells`<br>`timing_optimization_overlap_excess_area`<br>`timing_optimization_outside_die_area` | DB 未放置标准单元数、重叠多计面积、Die 外面积。非零时检查对应位置和下游合法化结果。 |

## 12. `routing` · ECC

先读步骤文件 `/routing/stage_measured`，再分别核对 DB、图层分配（LA）、详细布线（DR）和 VR 检查。独立 DRC 见第 15 节。

路由器用 `PA`、`SA`、`PR`、`LA`、`SR`、`TA`、`DR`、`VR` 标记各子阶段的测量状态。未测量的子阶段在当前格式中为 `null`。没有提交轮时，`DR_samples` 仅供排查过程。可在 `route_layer_metrics` 查看 LA 和 DR 的分层统计。

| 指标 ID | 含义与判读 |
|---|---|
| `route_wirelength`<br>`route_via_count` | DB 的 `Nets` 布线总长和过孔数。DB 路由线长已是 µm。DR 和 VR 的线长仅在 `wirelength_unit` 缺省或为 `um` 时读取，不能再除以 DBU。 |
| `route_la_total_demand`<br>`route_la_total_overflow` | LA 总需求和总溢出。明确 `LA=false` 时两项不列为必需。旧数据需非空需求或溢出分层表，或有正的总需求或溢出。 |
| `routing_committed_dr_iter`<br>`routing_active_nets_connected` | 已提交的 DR 轮号、iRT 活动网络是否连通。仅显式提交且匹配成功时才发布轮号。检查轮号能否唯一匹配 `DR[].iter`，不能直接取数组末项。 |
| `route_dr_total_violation_count`<br>`route_dr_total_patch_count`<br>`route_dr_total_wirelength`<br>`route_dr_total_via_count` | 选中轮次的违例数、补丁数、总线长和过孔数。按层查 `routing_dr_hotspots`，只列非零违例，按数量降序。 |
| `routing_vr_among_net_total_violation_num`<br>`routing_vr_within_net_total_violation_num`<br>`routing_vr_total_wire_length`<br>`routing_vr_total_patch_num` | 仅在 `VR=true` 时记录跨网络违例、网内违例、VR 线长和补丁数。不要把 DR、VR 和 DRC 的违例相加。 |

仅当旧报告同时缺少 `stage_measured` 和 `committed_dr_iter`，且所有轮号都是互异的非负整数时，才按最大轮号回退。`source.selection=legacy_max_iteration` 表示推断，置信度为 medium。缺轮号、提交轮找不到或匹配不唯一时，不能以零违例判通过。

## 13. `filler` · ECC

区分最后一次 iMJ 填充插入（天线修复后，步骤文件 `/filler`）和步骤完成时的 DB。

| 指标 ID | 含义与判读 |
|---|---|
| `filler_inserted_count`<br>`filler_inserted_area_um2` | 本次插入的实例数及其面积之和。不要用相邻两步实例总数之差代替。 |
| `filler_unfilled_sites`<br>`filler_short_gaps` | 未填满的站点数、短于最小可用填充单元的间隙数。短间隙内的空站点已计入前者。 |
| `filler_filler_count`<br>`filler_filler_area` | iDB 识别的已放置核心填充单元数及其在核心内的并集面积。仅带电源地引脚的普通 CORE 也可能被 iMJ 用于填充，不一定被 DB 归为 spacer。 |
| `filler_uncovered_row_area`<br>`filler_overlap_excess_area`<br>`filler_outside_die_area` | 可用行面积减去其中已覆盖的面积、重叠多计面积、Die 外面积。核对 `core_physical_occupancy` 和第 15 节的 DRC。 |

## 14. `lvs` · ECC

先查总违例，再按连接性和实体数量定位差异。

| 指标 ID | 含义与判读 |
|---|---|
| `lvs_count` | 步骤文件显式 `violation_count` 优先，兼容 `/lvs` 嵌套格式。仅缺显式字段且 `violations` 是未标为截断、采样或不完整的数组时才取长度。显式值无效时不以空数组替代。 |
| `lvs_routing_open_count`<br>`lvs_routing_short_count` | `connectivity` 中 Routing 行的开路、短路数。`lvs_entity_counts` 比较网表与 DEF 的实体数量。分项未必覆盖所有 LVS 问题。 |

## 15. `drc` · ECC

检查规则覆盖范围，并按规则和图层处理热点。运行成功后仍应检查质量门禁。

| 指标 ID | 含义与判读 |
|---|---|
| `drc_count` | 步骤文件 `/drc/number` 的总违例数。查 `drc_rule_layer_summary` 和可用的 `analysis/qor_hotspots.json`。总数为零只说明本次执行的检查未报告违例。 |

## 16. `antenna_check` · ECC

天线检查是建议性步骤。先核对步骤文件中 `/antenna_check` 的覆盖范围，再解释违例。

| 指标 ID | 含义与判读 |
|---|---|
| `antenna_violation_count`<br>`antenna_signal_net_count`<br>`antenna_gate_pin_count` | 天线违例数、信号网络数、具有栅极面积信息的引脚数。 |
| `antenna_check_pins_missing_antenna_info`<br>`antenna_check_partial_areas_dropped`<br>`antenna_check_skipped_segments`<br>`antenna_check_conductors_out_of_range` | 缺天线信息的引脚、丢弃的部分面积记录、跳过的线段、越界导体的计数。覆盖有缺口时，零违例不足以证明所有对象均已检查。 |

## 17. `post_route_lec` · LEC

检查综合参考网表与后端提交网表是否等价。插入的 `lec@synthesis` 比较 RTL 和映射网表，后续 `lec@<step>` 通常用综合网表作参考。使用 `synthesis_lec` 时先运行综合，再执行 `lec@synthesis`。

以 `output/<design>_<step>_result.json` 的 `status` 为准，只有 `proven` 表示已证明等价。核对 `golden_kind`、`golden_sha256`、`gate_sha256`。Kepler Formal 的步骤文件 `/lec` 还提供 `proven`、`verdict`、`sat_result` 和可用的输入输出端口统计。进程返回码、单条日志和其他步骤的 QoR 分数都不能替代证明。此处不要求 `analysis/qor_metrics.json`。

## 18. `rcx` · ECC

先核对 SPEF 文件及解析结果，再读各角寄生参数。

| 指标 ID | 含义与判读 |
|---|---|
| `rcx_spef_file_count`<br>`rcx_expected_corner_count`<br>`rcx_missing_corner_count`<br>`rcx_spef_parse_failure_count` | SPEF 文件数、预期角数、缺失角数、解析失败数。文件存在不代表可解析。 |
| `rcx_coverage_expected_count`<br>`rcx_coverage_available_count`<br>`rcx_coverage_missing_count`<br>`rcx_coverage_unparseable_count` | 步骤文件 `signoff_metrics.coverage` 的预期、可用、缺失、不可解析角数。按 `rcx_corner_coverage` 的角名与原因排查。 |
| `rcx_worst_total_capacitance_ff`<br>`rcx_worst_coupling_capacitance_ff`<br>`rcx_worst_total_resistance_ohm` | 解析成功各角的总电容、耦合电容（fF）和总电阻（Ω）分别取最大值。三个最大值可能来自不同角。 |
| `rcx_output_def_exists`<br>`rcx_output_gds_exists` | RCX 输出 DEF 和 GDS 的存在标志。 |

## 19. `sta` · ECC

按 `feature/<STA角>/<RC角>/qor_summary.json` 核对角摘要。看每条记录的 `corner`，路径问题查 `analysis/sta_timing_issues.json`。路径组统计见 `sta_path_group_metrics`。

| 指标 ID | 含义与判读 |
|---|---|
| `sta_corner_count`<br>`sta_expected_corner_count`<br>`sta_missing_corner_count` | 读到的摘要数、预期摘要数、两者之差。差额可能包含文件存在但解析失败的角。 |
| `sta_coverage_expected_count`<br>`sta_coverage_available_count`<br>`sta_coverage_missing_count`<br>`sta_coverage_unparseable_count` | 步骤文件 `signoff_metrics.coverage` 的预期、可用、缺失、不可解析角数。按 `sta_corner_coverage` 的角名与原因排查。 |
| `sta_setup_wns`<br>`sta_hold_wns`<br>`sta_setup_tns`<br>`sta_hold_tns` | 各自在有值的角中取最小值（ns）。两个 wns 字段保留有符号最差裕量 WS，正值代表余量。评分用 WNS = min(0, WS)。TNS 是总负裕量。 |
| `sta_target_frequency_mhz`<br>`sta_frequency_mhz`<br>`sta_suggested_frequency_mhz` | SDC 提供的有效目标频率、各角可用频率的最小值和过供给重定标建议（MHz）。当 setup 裕量位于保护带内时不给出建议。核对目标和时钟约束后再比较。 |
| `sta_setup_violation_count`<br>`sta_hold_violation_count`<br>`sta_max_transition_violation_count`<br>`sta_max_capacitance_violation_count`<br>`sta_max_fanout_violation_count` | 建立、保持、最大转换时间、最大电容、最大扇出的违例数。每项分别要求所有配置角都有对应计数才能求和，同一对象可能在多个角重复计数。 |

## 20. `power_analysis` · ECC

用步骤文件的 `/power_summary` 查本阶段功耗。核对电压、时钟频率、RC 角和活动率来源。使用默认活动率时只能作为估算。

| 指标 ID | 含义与判读 |
|---|---|
| `power_analysis_internal_uw`<br>`power_analysis_switching_uw`<br>`power_analysis_dynamic_uw`<br>`power_analysis_leakage_uw` | 内部、开关、动态和漏电功耗（µW）。动态功耗已包含内部和开关功耗。 |
| `power_analysis_computed_total_uw`<br>`power_analysis_operating_voltage_v` | 总功耗为动态加漏电（µW），两项都有效才计算。工作电压（V）来自步骤文件根级的 `/operating_voltage_v`。 |

## 21. `emir` · ECC

先核对步骤文件的 `/emir` 工艺和覆盖信息，再解释压降与电迁移。该步骤提供建议性结果。

| 指标 ID | 含义与判读 |
|---|---|
| `emir_technology_is_synthetic`<br>`emir_exploratory` | 合成工艺和探索模式标志。任一为真时，结果不能作为工艺签核依据。 |
| `emir_ir_drop_ratio` | 取供电轨相对压降与地弹相对值的最大值（ratio，限制在 0 到 1）。地弹按采样中最低正标称电压归一。 |
| `emir_em_violation_count`<br>`emir_em_applicable`<br>`emir_em_evaluated`<br>`emir_em_coverage_percent` | 已评估对象中的 EM 违例数、适用数、已评估数和评估覆盖率（%）。没有已评估对象时不报零违例。无适用对象时不报覆盖率。 |
| `emir_em_no_rule`<br>`emir_em_invalid_input`<br>`emir_em_excluded` | 无适用规则、输入无效、排除的对象数。检查规则和输入是否足以支持结论。 |
| `emir_pg_unmapped_power_current_a`<br>`emir_pg_unmapped_ground_current_a`<br>`emir_pg_supplies_without_both_contacts`<br>`emir_pg_coverage_percent` | 未映射的电源和地电流（A）、缺少完整接触的供电项数、已分析电源侧功耗占显式供电总功耗的百分比。只在分母为正时报告百分比。 |

分轨表 `emir_worst_rails` 先按网络取最大绝对电压偏差，再按 mV 降序保留最多 32 项。用 `net`、`x_um`、`y_um` 和 `layer` 定位。表按绝对偏差排序，首行未必对应最差相对压降。

## 22. `harden` · ECC

核对交付视图，再查上游签核结论和工作区清单。

| 指标 ID | 含义与判读 |
|---|---|
| `harden_gds_exists`<br>`harden_lef_exists`<br>`harden_lib_exists`<br>`harden_artifact_missing_count` | GDS、LEF 和 Liberty 文件存在标志及缺失文件种类数。 |
| `harden_gds_readable`<br>`harden_lef_readable`<br>`harden_lib_readable` | 对应文件能否读到至少一个字节。缺少明确路径或无法唯一选择文件时可能缺项。仍需核对顶层名、引脚、版图与时序库的一致性。 |

## 示例：为什么填充后利用率没变？

一次 GCD 示例运行得到下表。示例使用 ICS55，目标核心利用率为 40%。表中是实测比率换算的百分数，不能作为其他设计的通过阈值。

| 指标 | `routing` | `filler` |
|---|---:|---:|
| `die_utilization` | 39.52% | 39.52% |
| `core_utilization` | 45.41% | 45.41% |
| `effective_std_cell_utilization` | 51.32% | 51.32% |
| `core_physical_occupancy` | 56.92% | 100.00% |

本例 iMJ 插入 579 个实例，共 1,331.64 µm²，剩余站点数为 0。填充占用了空白位置，逻辑面积和可用行容量保持不变。另一个值得对照的字段是 `routing.step.json` 的 `/routing/stage_measured/LA`。本例为 false，因此 LA 溢出量缺失，不能读成 0。

维护时可核对 [基础指标映射](../../chipcompiler/tools/ecc/metrics.py)、[阶段指标与明细](../../chipcompiler/tools/ecc/phase_metrics.py)、[轮次和来源选择](../../chipcompiler/tools/ecc/feature_evidence.py) 与 [DEF 差量](../../chipcompiler/tools/ecc/phase_actions.py)。
