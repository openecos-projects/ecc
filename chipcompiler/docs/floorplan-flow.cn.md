# 分阶段 Floorplan 流程

下文路径中的 `NN` 表示步骤序号。请从工作区 `home/flow.json` 的对应 `steps[].directory` 读取实际目录名。

`rtl2gds` 预设将 floorplan 持久化为三个独立阶段，其前后流程顺序如下：

```mermaid
flowchart LR
    SYN[Synthesis\nYosys] --> LEC[lec@synthesis\n可选；由 insert_steps 插入]
    LEC --> PRE[pre_floorplan\necc]
    PRE --> MACRO[macro_placement\nDreamPlace]
    MACRO --> POST[post_floorplan\necc]
    POST --> PREPLACE[preplace\nSizer]
    PREPLACE --> PLACE[placement\nDreamPlace]
```

普通的 `ecc run` 会顺序执行这三个阶段。拆分后，每个阶段都有独立的产物、
日志和 flow 状态，可单独查看或重跑；这**不**表示当前流程会自动为 GUI 操作暂停。

## 三个阶段

| 持久化步骤名 | 工具 | workspace 目录 | 工作内容 |
| --- | --- | --- | --- |
| `pre_floorplan` | ecc | `NN_pre_floorplan_ecc/` | 设置 `clock` 时先标记时钟网络，再建立初始 die/core 规划并执行 simple floorplan。它从共享配置生成 `config/floorplan_ecc_simple.json`，并清空 `macro_placer.file_path`。 |
| `macro_placement` | DreamPlace | `NN_macro_placement_dreamplace/` | 基于 pre-floorplan 数据库运行仅宏单元摆放，然后写出 Tcl 宏位置交接文件。若设置了手工 `macro.placements`，则跳过 DreamPlace，使用配置刷新时渲染的 Tcl。 |
| `post_floorplan` | ecc | `NN_post_floorplan_ecc/` | 令共享 `floorplan_ecc.json` 的 `macro_placer.file_path` 指向 `macro_location.tcl`；随后完成 tracks、IO pin、tap/endcap、PDN、输出和分析。 |

`Floorplan` 仍只是共享配置键，不是可执行的 flow 步骤。在已有 workspace 上选择
步骤时，请使用上表中的三个持久化名称。

## 宏位置交接文件

宏单元摆放成功后，流程会写入 `config/macro_location.tcl`。改名之前创建的
workspace 若仍带有 `macro_localtion.tcl`，打开时会自动迁移。

该文件是 macro placement 和 post-floorplan 之间的 iDB/Tcl 交接文件。每个硬宏
使用如下命令表示，坐标单位为微米：

```tcl
placeInstance <instance> <x_micron> <y_micron> <orientation>
setInstancePlacementStatus -status fixed -name <instance>
```

`post_floorplan` 会通过 `floorplan_ecc.json`，以
`macro_placer.file_path` 将此文件交给 iFP。没有硬宏的设计可以使用空文件；
文件中列出的每个实例都必须存在于当前设计中，旧的四列 location 文本格式不能作为
交接文件使用。生成的方向值为 `R0`、`R90`、`R180`、`R270`、`MY`、`MX90`、`MX`
和 `MY90`。

手工宏位置通过 `macro.placements` 参数和 `ecc macro` 命令管理：

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
ecc macro remove u_ram0
ecc macro import /path/to/macro_location.tcl   # 采纳外部提供的交接文件
ecc macro show
```

只要 `macro.placements` 非空，创建或刷新 workspace 配置时都会把它渲染进
`config/macro_location.tcl`；此时 `macro_placement` 保留 load/save 流程但跳过
DreamPlace 宏摆放，由 `post_floorplan` 依据该文件将宏以 fixed 状态提交。删除
最后一个条目会清空参数并恢复 DreamPlace 自动摆放。不支持手工编辑该文件：未设置
`macro.placements` 时，重新运行 `macro_placement` 会重新生成交接文件。

若要求必须手摆宏，请在运行前设置 `macro.manual_placement true`（Studio 的
Flow Setup 卡片中显示为 **Manual macro placement**）。执行到 `macro_placement`
时，ECC 会检查 `macro.placements` 与生成的 `config/macro_location.tcl` 是否
都包含摆放；任一缺失都会把该步骤标记为未完成并提示先完成宏摆放。通过 Chip
Viewer 保存布局或执行 `ecc macro` 后重跑该步骤即可继续。应使用 DreamPlace 自动
摆放的设计不要启用此开关。

## 恢复与重跑

普通恢复会从第一个未成功的持久化步骤继续：

```bash
ecc run --workspace default --resume
```

已有 workspace 中，`--from` 和 `--to` 需要使用持久化的snake_case 步骤名。例如：

```bash
# 重新生成初始规划和宏位置交接文件。
ecc run --workspace default --from pre_floorplan --to macro_placement

# 不重跑宏摆放，直接应用现有或手工提供的 Tcl 交接文件。
ecc run --workspace default --from post_floorplan --to post_floorplan
```

重跑某一步会替换该步输出，并把下游步骤标记为需要重新执行。新建范围 workspace
时，`--from` 和 `--to` 必须同时给出，且需要预先声明入口步骤所需的设计输入。
完整规则见 [CLI 用户指南](ecc-user-guide.cn.md)。

## 配置

三个 floorplan 阶段共享 workspace 的 `config/floorplan_ecc.json`。
`pre_floorplan` 使用派生出的简单配置，令 `macro_placer.file_path = ""`；
`post_floorplan` 使用共享配置，将该路径设为宏位置交接文件。
ECC 不再生成 `macro_placer.mode`，刷新旧配置时会移除该字段；iFP 仍兼容旧 `auto`/`file` 值，IO placer 的模式不变。
请通过 `ecc param` 或 `ecc.toml` 参数修改已审核的 floorplan 设置，不要依赖每次
运行生成的字段。可调参数和 JSON 字段见
[配置参考](ecc-config-ref.cn.md)。

## 自动化边界

自动化代理（agent）和脚本改动 floorplan 时遵守以下约束。Floorplan 三个阶段之间通过受管的 `macro_location.tcl` 交接状态，不要直接编辑生成的文件来改设计。宏列表必须覆盖所有硬宏，坐标单位是 µm，orientation 必须取受支持的值。每次改动宏、die/core、密度或 padding，都要记下参数来源、单位、所在 workspace、会让哪些下游步骤失效，以及实际重跑了哪些范围；不要靠降低利用率或删掉宏来"凑"出布线收敛。
