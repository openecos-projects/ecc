# 分阶段 Floorplan 流程

下文路径中的 `NN` 表示步骤序号。请从工作区 `home/flow.json` 的对应 `steps[].directory` 读取实际目录名。

`rtl2gds` 预设将 floorplan 持久化为三个独立阶段，其前后流程顺序如下：

```mermaid
flowchart LR
    SYN[Synthesis\nYosys] --> LEC[lec@synthesis\n可选；由 insert_steps 插入]
    LEC --> PRE[pre_floorplan\necc]
    PRE --> MACRO[macro_placement\necc]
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
| `macro_placement` | ecc | `NN_macro_placement_ecc/` | 在初始布局上摆放硬宏，或保留手工摆放生成的 Tcl 交接文件。 |
| `post_floorplan` | ecc | `NN_post_floorplan_ecc/` | 令 `macro_placer.file_path` 指向 `macro_location.tcl`；随后完成 tracks、IO pin、tap/endcap、PDN、输出和分析。 |

`Floorplan` 仍只是共享配置键，不是可执行的 flow 步骤。在已有 workspace 上选择
步骤时，请使用上表中的三个持久化名称。

## 宏位置交接文件

按上图插入 `lec@synthesis` 后，`macro_placement` 由 `ecc` 在 `04_macro_placement_ecc/` 中执行。
默认的 `macro.engine = "ifp"` 使用原生 C++ iFP 在 CPU 上进行考虑设计规则（DRC）的解析式宏摆放，
无需 GPU 或 DreamPlace。若要使用 DreamPlace，可在 `ecc.toml` 的 `[params]` 下设置
`macro.engine = "dreamplace"`，或执行 `ecc param set macro.engine dreamplace --workspace default`。
两种引擎均由 `ecc` 执行。

两种自动引擎都会生成 `config/macro_location.tcl`。iFP 成功摆放后，ECC 会记录该文件的摘要。
当文件与 iFP 生成的内容一致时，`post_floorplan` 默认启用动态摆放 halo 和单层布线阻挡。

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

可以通过 Chip Viewer、`ecc.toml` 或 `ecc macro` 命令设置 `macro.placements`。

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
ecc macro remove u_ram0
ecc macro import /path/to/macro_location.tcl   # 采纳外部提供的交接文件
ecc macro show
```

只要 `macro.placements` 非空，创建或刷新 workspace 配置时都会把它渲染进
`config/macro_location.tcl`。`macro_placement` 照常加载和保存设计，跳过两种自动引擎。
`post_floorplan` 按文件中的坐标固定宏，使用配置的 halo 和阻挡设置。
未强制手摆时，删除最后一个条目即可恢复所选的自动引擎。自动重跑会覆盖对 Tcl 的手工修改。

若要求必须手摆宏，请在运行前设置 `macro.manual_placement true`（Studio 的
Flow Setup 卡片中显示为 **Manual macro placement**）。执行到 `macro_placement`
时，ECC 会检查 `macro.placements` 与生成的 `config/macro_location.tcl` 是否
都包含摆放；任一缺失都会把该步骤标记为未完成并提示先完成宏摆放。通过 Chip
Viewer 保存布局或执行 `ecc macro` 后重跑该步骤即可继续。需要自动摆放的设计请关闭此开关。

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
iFP 摆放宏时使用步骤目录下的 `data/macro/floorplan_ecc_macro.json`，同样清空该路径。
交接文件通过 iFP 摘要校验后，`post_floorplan` 在 `floorplan_ecc_post.json` 中指定 Tcl 路径，
使运行时保护设置只对本次运行生效。手工摆放使用共享配置。
ECC 不再生成 `macro_placer.mode`，刷新旧配置时会移除该字段；iFP 仍兼容旧 `auto`/`file` 值，IO placer 的模式不变。
请通过 `ecc param` 或 `ecc.toml` 参数修改已审核的 floorplan 设置，不要依赖每次
运行生成的字段。可调参数和 JSON 字段见
[配置参考](ecc-config-ref.cn.md)。

## 自动化边界

自动化代理（agent）和脚本改动 floorplan 时遵守以下约束。Floorplan 三个阶段之间通过受管的 `macro_location.tcl` 交接状态，不要直接编辑生成的文件来改设计。宏列表必须覆盖所有硬宏，坐标单位是 µm，orientation 必须取受支持的值。每次改动宏、die/core、密度或 padding，都要记下参数来源、单位、所在 workspace、会让哪些下游步骤失效，以及实际重跑了哪些范围；不要靠降低利用率或删掉宏来"凑"出布线收敛。
