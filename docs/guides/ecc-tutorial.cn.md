# ECC CLI 入门教程：从零跑通 RTL → harden 并产出签核包

本教程面向第一次接触 ECC 的用户：从一台只有 Linux 系统的机器开始，安装 `ecc` 命令行工具，把一个 Verilog RTL 设计（[gcd](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/gcd.v)，最大公约数计算单元）一路跑完 **综合 → 布局布线 → 物理验证 → 逻辑等价性检查（LEC）→ 时序签核 → harden** 全流程，最终拿到：

- **Harden 交付物**：GDS 版图、抽象 LEF、时序 LIB；
- **签核包** `gcd_signoff_package.tar.gz`（含 RTL/配置/交付物/LEC 证明/报告等）；
- **三份报告**：设计总结（文本）、QoR 总分、签核清单。

全程以主线 [ICS55 v2（9T）PDK](https://github.com/openecos-projects/icsprout55-pdk)（开源 55nm 工艺）为目标工艺。文中的物理设计数值来自 gcd 示例运行，随安装的工具链变化。示例目录为 `~/ecc-demo`。

> ICS55 9T 标准档即可运行 gcd 全流程。安装耗时取决于网络，运行耗时取决于主机性能和启用的检查项。

## 全流程一览

```mermaid
graph LR
    A[安装 ecc CLI<br/>+ PDK + Yosys] --> B[ecc init gcd<br/>建项目放 RTL]
    B --> C[ecc doctor / check<br/>环境与配置体检]
    C --> D[ecc run --preset rtl2gds<br/>22 步全流程]
    D --> E[ecc status / log<br/>查看结果与日志]
    E --> F[ecc signoff export<br/>签核包 tar.gz]
    E --> G[ecc report summary<br/>设计总结报告]
    E --> H[ecc report qor / checklist<br/>QoR 与签核清单]
```

## 1. 环境要求

| 项 | 要求 |
|---|---|
| 操作系统 | Linux x86_64（其他架构需自行交叉验证） |
| 基础命令 | `bash`。手动安装还需要 `sha256sum`、`tar`、`git`、`make`、`curl` 和 `bzip2`。 |
| 磁盘空间 | 首次安装标准档至少预留 6 GiB，完整档至少 15 GiB。按解析计划核对空间，另为工作区预留空间。 |
| 网络 | 可访问签名快照的发行源。手动安装时需要访问 GitHub 上的 PDK 和 OSS CAD Suite。 |
| Python / 依赖 | **无需**。ecc-tools、DreamPlace 等已捆绑在 CLI 包内 |

## 2. 安装 ecc CLI（从零）

### 2.1 使用已签名的 9T 快照

以下命令适用于 Linux x86_64（glibc ≥ 2.34、fontconfig、libxcb）。使用已通过独立可信渠道核验
发行版和根公钥的 [ecosup](https://github.com/openecos-projects/ecos-installer)。
先向发行方确认可用的签名 9T 快照、完整 SHA-256 和对应的 ECC 提交号。
如果还没有可信客户端或匹配的快照，请使用下文的源码构建方法。
旧的公开引导脚本可能安装不兼容的 PDK。

先查看解析计划。标准档包含 ECC、Yosys、Sizer、Kepler Formal 和 ICS55 v2（9T），
5 组 Liberty 覆盖默认 STA 的 13 个签核场景。

```bash
ecosup --json resolve --profile cli --with-toolchain --pdk-profile standard
```

核对 `plan` 记录中的 `pdk_profile` 为 `ics55-9t-standard`、`disk_ok` 为 `true`，
且 `snapshot_digest` 与发行方确认的摘要一致。匹配后在 Bash 中输入该摘要。
请在 `resolve` 与 `install` 中使用相同的渠道和镜像选项。私有服务使用发行方提供的
`--mirror URL`，若有独立的信任根，请在每次调用 `ecosup` 时都加上 `--trust-root FILE`。

```bash
read -r -p '已核对的快照 SHA-256> ' digest &&
[[ $digest =~ ^[0-9a-f]{64}$ ]] &&
ecosup install --profile cli --with-toolchain --pdk-profile standard \
  --expected-snapshot "$digest" &&
ecosup doctor --verify-integrity
```

安装和完整性检查均成功后，在项目和工作区之外检查刚激活的环境，避免已有的
`ecc.toml` 覆盖受管 PDK 路径。

```bash
ecosup exec --profile cli -- ecc version --json
ecosup exec --profile cli -- ecc pdk verify --profile standard --json
```

确认 `commit` 匹配上述 ECC 提交，`cli_protocol_version` 为 2，`workspace_schema_version` 为 3，
`pdk_schema` 为 `ics55-v2`，且 `supported_pdk_profiles` 包含 `ics55-9t-standard`。
只有 PDK 验证通过后才继续。版本号本身无法区分支持的工艺。

直接安装后可在当前 Bash 会话定义以下函数，后文的 `ecc` 命令就会使用已验证的工具链和
`ECC_PDK_ROOT`。新终端中请重新定义该函数，或直接使用 `ecosup exec --profile cli -- ecc`。

```bash
ecc() { ecosup exec --profile cli -- ecc "$@"; }
```

### 2.2 从源码运行（可选）

按 [README](https://github.com/openecos-projects/ecc/blob/main/README.cn.md#源码构建) 带 `--recursive` 克隆仓库（`chipcompiler/thirdparty/` 会拉取 `ecc-tools` 和 `ecc-dreamplace`），再参照 [开发指南](https://github.com/openecos-projects/ecc/blob/main/docs/development.cn.md) 配置 `uv` 工作区：

```bash
git clone --recursive https://github.com/openecos-projects/ecc.git
cd ecc
uv sync --no-build-isolation-package ecc-dreamplace --no-build-isolation-package ecc-tools-bin
source .venv/bin/activate
ecc version --json
```

核对 `git rev-parse HEAD` 与 `ecc version --json` 的提交号，按第 2.1 节检查协议字段。
若检出的版本不支持 `ics55-v2`，请停在此处，改用已经核验的 9T 提交并重新同步子模块和工作区。
继续使用已激活的虚拟环境，直接从第 2.3 节的 PDK 配置开始。

### 2.3 手动安装（可选）

在新的 Bash 会话中操作。若发行方提供已核验的 9T 版本，可从
[ECC 发布页](https://github.com/openecos-projects/ecc/releases) 的对应标签下载
`ecc-cli-linux-x86_64.tar.gz`。将归档的 SHA-256 与可信发布记录核对，匹配后解压到空目录。
如果没有已确认的构建，请使用源码方式。

```bash
sha256sum ecc-cli-linux-x86_64.tar.gz
```

摘要匹配后继续。

```bash
mkdir -p "$HOME/.local" &&
ecc_dir=$(mktemp -d "$HOME/.local/ecc.XXXXXXXX") &&
tar -xzf ecc-cli-linux-x86_64.tar.gz -C "$ecc_dir" &&
"$ecc_dir/ecc" version --json
```

保持 `ecc` 和 `_internal/` 同目录。先核对提交号和上文的协议字段，再将该目录用于当前会话。

```bash
export PATH="$ecc_dir:$PATH"
```

**配置主线 PDK**。从源码运行时，也可从这一步开始。以下命令固定主线提交，
检查 `VERSION`，再通过 `make unzip` 校验并解包七个 Liberty 和 GDS 补充包。

```bash
mkdir -p "$HOME/.local" &&
pdk_dir=$(mktemp -d "$HOME/.local/ics55.XXXXXXXX") &&
git clone --no-checkout https://github.com/openecos-projects/icsprout55-pdk.git "$pdk_dir" &&
git -C "$pdk_dir" checkout --detach 525ac37736bc43223259d853e20314f5bf60fe33 &&
test "$(cat "$pdk_dir/VERSION")" = ics55-v2 &&
make -C "$pdk_dir" unzip &&
export ECC_PDK_ROOT="$pdk_dir" &&
ecc pdk verify --root "$ECC_PDK_ROOT" --pdk ics55 --profile standard --json
```

**配置后端工具**。从 [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases)
获取带内置 slang 的 Linux x86_64 构建，使用 Yosys 0.67 或更高版本。
核对归档后将其保存为 `oss-cad-suite.tgz`。

```bash
oss_dir=$(mktemp -d "$HOME/.local/oss-cad.XXXXXXXX") &&
tar -xzf oss-cad-suite.tgz -C "$oss_dir" &&
export CHIPCOMPILER_OSS_CAD_DIR="$oss_dir/oss-cad-suite" &&
"$CHIPCOMPILER_OSS_CAD_DIR/bin/yosys" -V
```

完整流程还需与当前 ECC 构建匹配的 Sizer 和 Kepler Formal。按[开发指南](https://github.com/openecos-projects/ecc/blob/main/docs/development.cn.md)
配置后，用 `ecc doctor` 核对工具。

如需为项目单独保存路径，在第 3 节建好项目后进入项目根目录，再运行以下命令。

```bash
ecc pdk set-root "$ECC_PDK_ROOT"   # 已就绪的 PDK 直接接入（写入 ecc.toml）
ecc pdk show                     # 查看生效的 PDK root 与来源
ecc pdk verify --profile standard # 检查标准档与项目所需资源
# 如需恢复环境变量选择，运行 ecc pdk unset
```

### 2.4 验证安装

```console
$ ecc version
ecc 0.1.0a12
dreamplace 0.1.0a7
ecc_tools 0.1.0a13
runtime ECC CLI
yosys 0.69+24
sizer 0.1.0-alpha
klayout 0.30.2
```

再做一次环境体检（在任意目录均可；只有**必需项**失败才返回非零）：

```console
$ ecc doctor
[status]
  doctor: environment
  status: failed             # 缺少必需组件时返回 rc=1
  checked: 9
  failed: 1
  attention: 0
  run: ecc run
  component: yosys
  status: pass
  required: True
  detail: ~/.local/oss-cad-suite/bin/yosys
  installed_at: 2026-10-21T08:30:55+00:00
  component: yosys-slang
  status: pass
  required: True
  detail: read_slang frontend available
  component: ecc-tools       # dreamplace / kepler-formal / pdk 同理，逐项列出
  ...
  component: sizer
  status: fail
  required: True             # doctor 和 Timing optimization 均要求该组件
  ...
```

`installed_at` 是由已解析安装路径的文件系统元数据推导出的 best-effort UTC
时间；路径不可用时省略该字段。

必需项（yosys、yosys-slang、ecc-tools、dreamplace、sizer、kepler-formal、pdk；可选 klayout）全部 `pass` 后，`ecc doctor` 才会成功。kepler-formal 负责等价性检查：布线后 LEC 与 §4.1 插入的综合级检查。就绪的 Sizer 同时需要可执行文件和 runtime root。完整 `rtl2gds` 流包含 Timing optimization 步骤；新建或 `--overwrite` 的 `rtl2gds` 会在启动预检中检查 Sizer，缺失时以 `env_not_ready` 失败。已有 workspace 或 `--workspace` 重跑不预检，缺 Sizer 时仍可能在流中段失败。缺组件时按 `ecc doctor` 的提示排查。使用受管后端时，按第 2.1 节重新核对工具链快照。

## 3. 创建第一个项目

### 3.1 初始化

```console
$ mkdir ~/ecc-demo && cd ~/ecc-demo
$ ecc init gcd --example gcd
[init]
  project: gcd
  status: created
  path: gcd
  check: ecc check --project gcd
  run: ecc run --project gcd

$ cd gcd
```

生成项目骨架：

```
gcd/
├── ecc.toml                         # 项目配置
├── project.json                     # 项目标识和 workspace 登记
├── rtl/gcd.v                        # GCD RTL
└── timing_constraints_template.tcl  # 五组时序输入模板，见 §3.3

# workspace 由首个 ecc run 创建：缺省为 gcd/default/，并写入 project.json 登记；
# 可用 ecc run --workspace <名称> 创建其他受管 workspace。旧布局 runs/<id>/ 不再迁移，请新建项目与 workspace。
```

### 3.2 检查 RTL

`--example gcd` 会将内置的 16 位减法型 GCD 示例写入 `rtl/gcd.v`，同时设置
`design.rtl`，无需额外下载文件。若使用不带 `--example` 的 `ecc init gcd`，
请自行准备源文件，再用 `ecc project set design.rtl rtl/gcd.v` 登记路径。

源文件也可以留在项目外：`ecc project set design.rtl /path/to/filelist.f` 直接引用外部 filelist，不会复制到项目根目录；创建 workspace 时才把输入保存到其 `origin/`。语法见 [examples/gcd/README.md](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/README.md#using-filelist) 与 [filelist 语法](https://github.com/openecos-projects/ecc/blob/main/docs/specification/filelist-grammar.md)。

### 3.3 认识 ecc.toml

```toml
[design]
name = "gcd"
top = "gcd"              # 顶层模块名
rtl = ["rtl/gcd.v"]
clock_port = "clk"
frequency_mhz = 100.0
sdc = "timing_constraints_template.tcl" # 修改该文件设置时钟
# 非 RTL 范围可按需声明入口输入：
# netlist = "inputs/gcd.v"
# golden_netlist = "inputs/gcd-golden.v"
# def = "inputs/gcd.def"
# spef = "inputs/gcd.spef"

[pdk]
name = "ics55"           # 本教程使用 ICS55 主线 v2（9T）
root = ""                # 留空时从环境变量读取目录

[flow]
# preset: rtl2gds | syn_sta | synthesis_lec
preset = "rtl2gds"       # 本教程使用的完整 RTL-to-Harden 流程
```

内置 gcd 示例的默认顶层 `gcd` 和时序模板中的 `clk`/100 MHz 已匹配。换成自己的设计时，修改 `ecc.toml` 中的 `top`、`rtl`，并填写时序模板中的 `primary_clocks` 命令。

以下命令演示如何改用自己的设计。继续运行 gcd 示例时请跳过这组命令。

除了用编辑器改 `ecc.toml`，也可以用 `ecc project` 命令组直接改声明（写入 `ecc.toml`，保留注释；详见[用户指南 §8.5](ecc-user-guide.cn.md#85-project--workspace--编辑项目资源与刷新-workspace)（终端：`ecc doc ug --lang cn`））：

```bash
ecc project set design.top my_chip            # 设置一条声明
ecc project set design.rtl rtl/cpu.v rtl/uart.v   # 整体替换 RTL 列表
ecc project add design.rtl rtl/sram.v         # 追加一个 RTL 源
ecc project remove design.rtl rtl/sram.v      # 删除一个 RTL 源
ecc project set design.sdc /path/to/timing_inputs.tcl  # 指定其他五组时序输入文件
ecc project set flow.preset syn_sta           # 切换 preset
ecc project show                              # 查看 ecc.toml 里声明的字段
```

两个要点：

- **时序输入**：`ecc init` 在 `timing_constraints_template.tcl` 中生成五个 TOML 字符串，默认 `clk`/100 MHz。直接修改这个文件，不在项目 TOML 中填约束。ECC 保存输入副本，再生成 `origin/pre_CTS/` 和 `origin/post_CTS/` 下的可执行 Tcl；完整 SDC 必须先转换。详见[五组时序输入格式](ecc-config-ref.cn.md#17-用户填写的五组时序输入)；
- `ecc init` 将 `pdk.root` 留空。选择 **PDK 目录** 时，项目优先读取 `ecc.toml` 的 `pdk.root`，
  留空时依次读取 `ECC_PDK_ROOT` 和 `CHIPCOMPILER_ICS55_PDK_ROOT`，以首个非空变量为准。
  受管环境中的 `ecosup exec` 会设置 `ECC_PDK_ROOT`。用 `ecc pdk show` 核对来源，
  若报 `pdk_root_unavailable`，请用 `ecc pdk set-root DIR` 指定目录或设置环境变量。

### 3.4 校验

```console
$ ecc check
[check]
  project: gcd
  status: checked
  config: ecc.toml
  inspect: ecc status
  run: ecc run
  rtl: pass
    path: rtl/gcd.v
  inspect: ecc check
rc=0
```

`ecc check` 校验配置必填项与 PDK 内容（tech LEF / LEF / liberty）；RTL 源文件的存在性由 `ecc run` 在创建 workspace 时按入口步骤校验。**先 check 再 run**——配置错误在这里就能发现，不必等到 flow 中途失败。

## 4. 运行 RTL → harden 全流程

### 4.1 启动

`rtl2gds` preset 一步到位跑到 Harden（产出 GDS + 抽象 LEF + 时序 LIB）。placement 后的 `diff_opt` **默认被跳过**（`[flow] skip_steps` 默认为 `["diff_opt"]`）。综合级等价性检查不在链路中，而是一个**插入步骤** `lec@synthesis`：用 kepler-formal 的时序等价性检查（SEC）比对 RTL 与综合网表。本教程保留 `diff_opt` 的关闭状态，并插入该检查：

```bash
# 插入综合级检查（向 ecc.toml 的 [flow] 写入 insert_steps = ["lec@synthesis"]）
ecc flow edit --insert lec@synthesis --yes

# 使用与当前 PDK 和工艺角匹配的工艺文件绝对路径。
ecc param set emir.technology_file_path /path/to/process.tech
ecc run --preset rtl2gds
```

（生成的 `ecc.toml` 已选择 `rtl2gds`；`--preset` 只对本次运行生效，不写回配置。）

交互终端下会实时渲染各步骤进度与日志尾部；输出重定向到文件时则静默执行，结束时打印汇总。跳过 `diff_opt` 并插入 `lec@synthesis` 后，本次运行共 22 步：

| # | 步骤 | 工具 | 作用 |
|---|------|------|------|
| 1 | synthesis | yosys | RTL 综合、工艺映射（slang 前端读入 SystemVerilog） |
| 2 | lec@synthesis | kepler_formal | 插入的等价性检查：RTL vs 综合网表（SEC） |
| 3 | pre_floorplan | ecc | 标记配置的时钟网络，建立初始 die 和 core |
| 4 | macro_placement | ecc | 使用 iFP 摆放硬宏或采用手工位置（§6.5），通过 Tcl 将位置交给 post_floorplan |
| 5 | post_floorplan | ecc | 读取宏位置文件，执行 floorplan、tracks、IO pin、tap cell 和 PDN |
| 6 | preplace | sizer | Sizer 布局前准备 |
| 7 | placement | dreamplace | 全局布局 |
| 8 | diff_sizing | dreamplace | 独立可微单元 sizing |
| 9 | cts | ecc | 时钟树综合（含扇出约束） |
| 10 | legalization | dreamplace | 布局合法化 |
| 11 | timing optimization | sizer | 时序优化（cell sizing） |
| 12 | routing | ecc | 布线 |
| 13 | filler | ecc | 填充单元插入 |
| 14 | lvs | ecc | 版图与原理图一致性检查 |
| 15 | drc | ecc | 物理规则检查 |
| 16 | antenna_check | ecc | 天线规则分析（advisory，不会单独中断 flow） |
| 17 | post_route_lec | kepler_formal | 逻辑等价性检查：综合网表 vs 布线后网表 |
| 18 | rcx | ecc | 寄生参数提取（多 corner SPEF） |
| 19 | sta | ecc | 多 corner 静态时序分析 |
| 20 | power_analysis | ecc | 使用提取的寄生参数进行功耗分析 |
| 21 | emir | ecc | IR drop 与电迁移分析（advisory） |
| 22 | harden | ecc | 硬化交付：GDS + 抽象 LEF + 时序 LIB |

```mermaid
graph LR
    A[Synthesis<br/>yosys] --> Q[lec@synthesis<br/>kepler_formal, inserted] --> B[Pre Floorplan] --> C[Macro Placement<br/>ecc] --> P[Post Floorplan] --> PP[Preplace<br/>sizer] --> D[Placement<br/>dreamplace]
    D --> DS[Diff Sizing<br/>dreamplace] --> E[CTS] --> F[Legalization<br/>dreamplace] --> T[Timing Opt<br/>sizer] --> G[Routing]
    G --> J[Filler] --> I[LVS] --> H[DRC] --> AN[Antenna Check] --> N[Post-route LEC<br/>kepler_formal] --> K[RCX] --> L[STA] --> W[Power Analysis] --> EM[EMIR] --> M[Harden<br/>GDS/LEF/LIB]
```

对新建或 `--overwrite` 的目标，`ecc run` 启动前会按目标 flow 实际步骤的工具映射预检组件：捆绑的 ecc-tools，以及 preset 选中的 Yosys、DreamPlace、Sizer（仅含 Timing optimization 的 flow，如 `rtl2gds`）。flow 含 LEC 步骤（`post_route_lec` 或插入的 `lec@…`）时预检 kepler-formal。缺失则以 `env_not_ready` fail-fast 并提示 `ecc doctor`。已有 workspace 或 `--workspace` 重跑不做预检，缺 Sizer 时仍可能在 Timing optimization 步骤失败。

### 4.2 观察进度（另开一个终端）

```bash
ecc status                 # 概览：run 状态 + 每步状态与耗时
ecc log                    # 列出全部日志文件（含尾部预览）
ecc log placement          # 直接查看某步日志内容（自动高亮 ERROR/WARNING 行）
```

```console
$ ecc status
[status]
  workspace id: default
  status: ongoing
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

  steps:
    synthesis (yosys) success 0:0:17
      log: ecc log synthesis --workspace default
    lec@synthesis (kepler_formal) success 0:0:1
      log: ecc log lec@synthesis --workspace default
    pre_floorplan (ecc) success 0:0:1
      log: ecc log pre_floorplan --workspace default
    macro_placement (ecc) success 0:0:5
      log: ecc log macro_placement --workspace default
    post_floorplan (ecc) success 0:0:1
      log: ecc log post_floorplan --workspace default
    placement (dreamplace) ongoing 0:0:40
      log: ecc log placement --workspace default
    cts (ecc) unstart
      log: ecc log cts --workspace default
    ...
```

### 4.3 完成

运行结束时（本文参考机器：流程总耗时 **4 分 23 秒**，峰值内存约 1.5 GB，大头是 DreamPlace 布局与多 corner STA）：

```console
$ ecc status
[status]
  workspace id: default
  status: success
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

  steps:
    synthesis (yosys) success 0:0:17
      log: ecc log synthesis --workspace default
    lec@synthesis (kepler_formal) success 0:0:1
    pre_floorplan (ecc) success 0:0:1
    macro_placement (ecc) success 0:0:5
    post_floorplan (ecc) success 0:0:1
    placement (dreamplace) success 0:0:47
    cts (ecc) success 0:0:19
    legalization (dreamplace) success 0:0:1
    timing_optimization (sizer) success 0:0:4
    routing (ecc) success 0:0:6
    filler (ecc) success 0:0:2
    rcx (ecc) success 0:0:0
    sta (ecc) success 0:2:35
    lvs (ecc) success 0:0:1
    post_route_lec (kepler_formal) success 0:0:1
    drc (ecc) success 0:0:2
    harden (ecc) success 0:0:11
rc=0
```

运行结束的汇总同样给出下一步提示（真实输出节选）：

```console
$ ecc run --preset rtl2gds
[workspace]
  workspace id: default
  status: success
  workspace: /home/user/ecc-demo/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default
```

某步失败时 `status` 为 `failed`，用 `ecc log <step>` 定位原因，处理方式见 §6–§8。再次执行 `ecc run`：已全部成功时是空操作（no_op），中断或失败时则从第一个非成功步骤自动续跑，已成功的步骤不会重跑。

### 4.4 结果都放在哪

每个受管 workspace 独立落在 `gcd/<workspace 名称>/`，创建前先登记到 `project.json`，声明的输入会复制到其 `origin/`。workspace 不保存第二份项目输入清单，每个步骤一个子目录，互不干扰：

```
default/
├── home/               # flow.json（步骤状态）+ params.toml + checklist.json
├── origin/             # 冻结的 RTL + 时序输入，以及 pre_CTS/、post_CTS/ 脚本
├── config/             # 各步骤实际生效的配置（ecc config <step> 查看）
├── 01_synthesis_yosys/    # 每步子目录内含 log/ script/ output/ report/ 等分类
├── 02_lec@synthesis_kepler_formal/   # 插入的 RTL vs 网表 SEC 检查
├── 03_pre_floorplan_ecc/
├── 04_macro_placement_ecc/
├── 05_post_floorplan_ecc/
├── ...
├── 17_post_route_lec_kepler_formal/   # LEC 等价性检查（output/<design>_post_route_lec_result.json）
├── 22_harden_ecc/
│   └── output/
│       ├── gcd_harden.gds     # 最终版图
│       ├── gcd_harden.lef     # 抽象 LEF（供上层集成做布线阻挡）
│       └── gcd_harden.lib     # 时序 LIB（供上层集成做 STA）
├── log/                # 全局日志
└── signoff/            # §5 生成的报告落在这里
```

Harden 交付物（真实产物）：

```console
$ ls -la default/22_harden_ecc/output/
gcd_harden.gds    7.3 KB   # GDSII 版图
gcd_harden.lef     14 KB   # 抽象 LEF
gcd_harden.lib    7.7 KB   # 时序 LIB
```

## 5. 产出签核包与报告

flow 全部步骤 Success 后，用 `signoff` / `report` 两组命令收尾。

本教程以下命令均在 `gcd/` 项目目录中执行，因此不必指定 selector。从其他目录操作时，传项目和受管 workspace 名称：

```bash
ecc signoff inspect --project /path/to/gcd --workspace default
ecc signoff export --project /path/to/gcd --workspace default -o /path/to/gcd_signoff_package.tar.gz
```

### 5.1 检查签核就绪度：ecc signoff inspect

先刷新已完成步骤的 analysis，再查看交付物是否齐全（即使 `blocked` 也返回 rc=0，真正的门禁在 export）：

```console
$ ecc signoff inspect
[signoff]
  status    : attention
  workspace : default
  export    : ecc signoff export -o <path>
  report    : ecc report summary

  groups:
    initial        ready      (2/2)     # 原始 RTL + SDC
    config         ready      (3/3)     # 必需的 db / rcx / sta 配置
    harden         ready      (3/3)     # GDS / LEF / LIB
    final_design   ready      (10/10)   # 最终 DEF/GDS/网表 + 各步报告
    sta            ready      (6/6)     # 多 corner 时序报告
    spef           ready      (4/4)     # 寄生参数文件
    reports        attention  (4/6)

  risks:
    [warning] Reports signoff attention
              Advisory analysis completed; review its report and coverage. Execution success is not a signoff verdict.
```

剩余的 `attention` 来自 warn 策略项：advisory 步骤 `antenna_check` 与 `emir` 即使运行成功也总是报告 attention，因为分析跑完并不等于签核结论，需要人工审阅其报告；缺失的可选签核包文件也以同样方式显示。warn 策略项不阻断导出；只有 `blocked`（必需项缺失或未通过）才会在 export 时被拒绝。签核包会收集 `config/` 下的全部文件，但导出只要求 `db_ecc.json`、`rcx_ecc.json` 与 `sta_ecc.json`。

### 5.2 导出签核包：ecc signoff export

```console
$ ecc signoff export -o gcd_signoff_package.tar.gz
[status]
  signoff: export
  status: exported
  path: /home/user/ecc-demo/gcd/gcd_signoff_package.tar.gz
  inspect: ecc signoff inspect
rc=0
```

包内文件数量会随生成的报告变化，按交付逻辑分组：

```
gcd_signoff_package/
├── README.md / manifest.json / summary.json   # 包说明与清单
├── initial/          # 设计输入：gcd.v、gcd.sdc、params.toml
├── config/           # 全部步骤配置（11 个 JSON + macro_location.tcl）
├── harden/           # Harden 交付物：gcd.gds / gcd.lef / gcd.lib
├── synthesis/        # 综合网表等中间交付
└── final/
    ├── design/       # 最终 DEF、GDS、网表、版图快照
    ├── timing/       # STA 各 corner 报告 + spef/（多 corner 寄生参数）
    └── reports/      # 各步骤 QoR 指标 + lec@synthesis/、post_route_lec/（两次 LEC 证明）
```

### 5.3 设计总结报告：ecc report summary

与 GUI「导出报告（文本）」同源，8 个分区（物理面积 / 时序收敛 / 时钟树 / 多 corner / 布线 / 功耗 / 物理验证 / 执行成本）：

```console
$ ecc report summary
[status]
  report: summary
  status: written
  path: /home/user/ecc-demo/gcd/default/signoff/gcd_design_summary.txt
  design: gcd
  bytes: 5894
  view: cat default/signoff/gcd_design_summary.txt
```

以下 gcd 报告节选展示了 `ics55-v2` 最终 STA 默认的 13 个场景。用 `cat` 查看上面的文件即可读取实际报告。

```
[ 1. PHYSICAL & AREA METRICS ]
  Die Area                2342.40 um² (0.0023 mm²)
  Core Utilization        40 %
  Total Instances         457                  Cells placed

[ 2. TIMING CLOSURE & PERFORMANCE ]
  Target Clock Period     10 ns                Target freq: 100 MHz
  Achieved Fmax           562 MHz              Max operating frequency
  Setup Slack (WNS / TNS) 8.22 ns / 0 ns       TIMING MET
  Hold Slack (WNS / TNS)  0.11 ns / 0 ns       TIMING MET

[ 4. MULTI-CORNER TIMING ]
  Corner                     Setup WNS   Setup TNS    Hold WNS    Hold TNS  Status
  MAX_125/Cworst               8.22 ns        0 ns     0.34 ns        0 ns  PASS
  ...（共 13 个 corner，全部 PASS）

[ 7. PHYSICAL VERIFICATION ]
  DRC Status               CLEAN (0 violations)  PASS
  LVS Status               MATCHED (Clean)       PASS

[ 8. FLOW EXECUTION COST ]
  Total Runtime            4m 23s
  Peak Memory Usage        1501.14 MB
```

> 报告不要求 flow 跑完——跑到哪一步就总结到哪一步，缺数据的指标显示 `—`。

### 5.4 QoR 总分：ecc report qor

运行 ECC-QoR V5，输出五个质量坐标（`timing`、`interconnect`、`area`、`power`、`robustness`）、阻断性和建议性可行性门禁和证据完整度。标量总分取可评估维度按 profile 加权归一化后的均值的 80%，再加上最低维度分的 20%；因此未声明功耗预算且没有基线参考时 `power` 为未知，不会拉低其余维度。任一阻断性门禁失败都使总分为 0 / `FAIL`；门禁未执行或证据损坏则为 `NOT_RATED`。下面是示意性的精简输出：

```console
$ ecc report qor
[status]
  report: qor
  path: default/signoff/gcd_qor_report.txt
  bytes: ...
  view: cat default/signoff/gcd_qor_report.txt
  design: gcd
  overall score: 98.0
  qor status: GREEN
  gate status: PASS
  dimensions: [{'dimension': 'timing', 'score': 100.0, 'state': 'OPPORTUNITY', 'features': ...},
               {'dimension': 'interconnect', 'score': 100.0, 'state': 'PASS', 'features': ...},
               {'dimension': 'area', 'score': 100.0, 'state': 'PASS', 'features': ...},
               {'dimension': 'power', 'score': None, 'state': 'UNKNOWN', 'features': ...},
               {'dimension': 'robustness', 'score': 94.1, 'state': 'PASS', 'features': ...}]
  status: written
```

怎么读这个结果：

- `gate status: PASS` 表示所有适用的阻断性门禁均已通过；高质量分不能掩盖 DRC、LVS、时序或 Harden 交付物失败；
- `power: UNKNOWN` 表示缺少功耗测量或有效的预算／基线参考；在 balanced profile 中，它的权重会分配到可评估维度，不按零分处理；
- 报告文件还包含证据指数、五维说明、确定性诊断和按优先级排列的干预假设。全部公式与 JSON 契约见 [QoR 参考手册](ecc-qor-ref.cn.md)。

### 5.5 签核清单：ecc report checklist

渲染 `home/checklist.json`（v3 签核清单）为状态报告，聚焦 **BLOCKED 项**：

```console
$ ecc report checklist
[status]
  report: checklist
  path: default/signoff/checklist_report.txt
  bytes: 3334
  checklist status: attention
  items: 58
  blocked: 0
  attention: 3
  summary counts: {'passed': 55, 'blocked': 0, 'attention': 3, 'unavailable': 0}
  status: written
```

所有必需清单项均 PASS（映射网表、各设计步骤交给下一步的 DEF 与网表、DRC clean、LVS clean、**LEC 等价性 proven**、SPEF 完整性、setup/hold 收敛、Harden GDS/LEF/LIB……）。ATTENTION 项均为 warn 策略项：总是要求审阅报告的 advisory 步骤 `antenna_check` 与 `emir`，以及缺失的可选签核包文件。它们不会阻断导出。

### 5.6 在 KLayout 中打开 step 的 GDS（可选）：ecc gdsview

部分 flow step 会在自己的 `output` 目录中发布 GDS。使用下面的命令在
KLayout 交互式查看器中打开指定 step 生成的唯一 GDS：

```bash
ecc gdsview --workspace default --step harden
```

命令会打开 GDS 并保持 KLayout 窗口直到用户关闭，不会保存 PNG。指定 step
没有 GDS 时会给出明确提示，并列出当前 workspace 中有 GDS 的其他 step；若
该 step 存在多个 GDS 候选文件，需要先消除歧义再重试。

### 5.7 打开原生版图查看器（可选）：ecc chipview

ECOS Studio 会把部分已完成步骤的交互式版图快照保存到该步骤的
`output/geometry` 目录。Harden 不在 geometry snapshot 集合中，因此请选择
`filler` 等更早的物理步骤。要使用与 ECOS Studio 点击版图缩略图相同的原生
Chip Viewer，请从 ECOS Studio AppImage 的内置终端运行：

```bash
ecc chipview --workspace default --step filler
```

命令读取 `13_filler_ecc/output/geometry/geometry.manifest` 及其 sidecar 文件，
不会读取 filler GDS，也不会生成 PNG。AppImage 内置终端会设置
`ECOS_CHIP_VIEWER_BIN`，指向 AppImage 内的 `chip-viewer-native`；开发环境
可以显式把该变量设置为可执行 Viewer 路径。若步骤快照、Viewer 或 Linux
图形环境缺失，命令会给出可执行的错误提示，不会切换到 GDS 查看命令。
Viewer 日志保存在 `default/.chip-viewer/logs/`。

## 6. 调参与重跑

跑通只是起点，后端迭代的日常是「改参数 → 重跑 → 对比」。

### 6.1 查看与修改参数

```bash
ecc param list                          # 简明列表：旧参数与已显式覆盖项
ecc param list --step cts               # CTS 的全部已审核字段
ecc param list --all                    # 所有步骤的完整 schema
ecc param show placement:place.target_density  # 单个参数：值/默认/范围/映射到哪个工具（DreamPlace 参数按步骤设置：<step>:<param>）
ecc param diff                          # 只看与默认值不同的
ecc param set placement:place.target_density 0.55 # 写入 ecc.toml（保留注释与格式）
ecc param set cts.skew_bound 0.05       # 直接修改 CTS 配置字段
ecc param set cts.routing_layer '[4, 5]' # 列表使用 JSON 字面量
ecc param unset placement:place.target_density    # 恢复默认
# workspace 局部覆盖——同样的命令加 --workspace；不改动 ecc.toml：
ecc param set placement:place.target_density 0.60 --workspace exp1   # 写入 exp1 的 home/params.toml
ecc param diff --workspace exp1                            # 与 exp1 创建时的取值对比
ecc param unset placement:place.target_density --workspace exp1      # 恢复 exp1 的原值
```

常用旧参数：`design.frequency_mhz`、`floorplan.core_util`、`place.target_density`、`route.top_layer`、`sta.max_paths`。其余静态工具字段通过每步 schema 提供，用 `--step` / `--all` 查找。workspace 的输入、输出、临时和生成路径不允许修改；PDK 路径参数可用 `ecc param set KEY VALUE` 设置：`pdk.tech`、`pdk.lefs`、`pdk.libs`、`pdk.mapping_file` 相对 `pdk.root` 解析，`pdk.sdc`/`pdk.spef` 是设计数据、相对项目目录解析，`pdk.root` 使用 `ecc pdk set-root`。完整说明见[用户指南 §9](ecc-user-guide.cn.md#9-param--参数管理)（终端：`ecc doc ug --lang cn`）。

`--workspace` 局部设置会把参数所属步骤及其后缀标记为待执行，下一次 `ecc run --workspace exp1` 只重跑这一段——只想微调一个参数时，比 `--overwrite` 整体重建便宜得多。注意只支持已审核参数（`ecc param list --all`），且参数所属步骤必须存在于该 workspace 的 flow 中。

### 6.2 创建受管 workspace

创建时命名 workspace，它会自动登记到 `project.json`：

```bash
ecc run --workspace exp1 --preset rtl2gds --set placement:place.target_density=0.55
ecc status --workspace exp1
ecc report qor --workspace exp1
```

`--set KEY=VALUE` 只对本次 workspace 创建生效并记入 provenance，不改 `ecc.toml`。`project.json` 生成后，项目级查看、签核和报告命令按已声明的 workspace 选择；多个活跃 workspace 时显式传 `--workspace NAME`。

### 6.3 重跑

后端迭代中常见的四种重跑场景（示例均针对 `default` workspace）：

**① 中断后继续**（最常用）：从第一个非成功步骤接着跑，已成功的步骤直接复用，不会重跑。

```bash
ecc run --workspace default --resume
# 不带 --resume 裸跑 ecc run --workspace default 效果相同：
# 已全部成功 → no_op；有失败/未跑步骤 → 自动从断点续跑
```

**② 调参后整体重跑**：`--set` 只在新建 workspace 时生效，重跑旧 workspace 改参数要用 `--overwrite`（或干脆开一个新 workspace 对比，见 §6.2）。只想微调一个参数时，§6.1 的 `--workspace` 局部设置更省——只会让受影响的步骤后缀失效。

```bash
ecc run --workspace default --overwrite            # 重建 default（有安全校验，只删真正的 ECC workspace 目录）
ecc run --workspace default --overwrite --set placement:place.target_density=0.55
```

同样的 `--overwrite` 重跑也是已有 workspace 吸收**入口输入、PDK 路径、`flow.preset`** 变更的方式——这些改动会改变 workspace 的输入快照或 flow 结构。若只想按当前 `ecc.toml` 重建 workspace 而**不执行**，用专用命令（适合批量运行前准备）。与所有新建 workspace 一样，refresh 仍会对所选流程范围执行启动工具预检，请先安装好对应工具：

```bash
ecc workspace refresh default                      # 按 ecc.toml 重建输入/配置，但不运行
ecc run --workspace default                        # 之后想跑再跑
```

refresh 会把受管 JSON 配置和 `macro_location.tcl` 与 `home/config-derived-manifest.json` 比对。如文件在上次派生后被改过，命令返回 `derived_configs_modified`，不替换 workspace。应通过 `ecc param`/`ecc macro`/`ecc.toml` 保留有意修改；只有明确要丢弃时才执行 `ecc workspace refresh default --force`。旧 workspace 若没有派生清单，因无比对基线，首次 refresh 会直接进行。

**③ 原地重跑一段/一步**（调试某步工具行为时用）：被重跑步骤的 `output/` 会被替换，其下游步骤标记为待重跑（输出保留）。

```bash
ecc run --workspace default --from cts --to routing  # 重跑 cts→routing 这一段（含两端）
ecc run --workspace default --from cts             # 从 CTS 重跑到底
ecc run --workspace default --only placement           # 只跑 place 一步（已成功则 no_op）
ecc run --workspace default --only placement --force   # 已成功也强制重跑这一步
```

**④ 从中间步骤新建范围 workspace**（手上已有现成网表/DEF 时）：新建时必须同时传 `--from` 与 `--to`，两端的步骤名这时写小写别名也可以（如 `cts`、`routing`）：

```bash
ecc run --workspace cts-only --from cts --to cts     # 只跑 CTS 一步的 workspace
ecc run --workspace pnr --from prefloorplan --to routing  # 从 pre-floorplan 到布线
```

**复用已有 post-floorplan 输出的完整示例**：从已有 workspace `2` 的 post-floorplan 输出创建一个新的 placement 到 routing workspace 时，不能把 DEF 直接传给 `ecc run`。placement 入口要求匹配的 `design.def` 和 `design.netlist`；先用 `ecc project` 写入项目配置，再创建新范围：

```bash
PROJECT=~/projects/benchmark/gcd
STEP_DIR=$(python3 -c 'import json,sys; print(next(s["directory"] for s in json.load(sys.stdin)["steps"] if s["name"] == "post_floorplan"))' < "$PROJECT/2/home/flow.json")
SOURCE="$PROJECT/2/$STEP_DIR/output"

ecc project set design.def "$SOURCE/gcd_post_floorplan.def.gz" --project "$PROJECT"
ecc project set design.netlist "$SOURCE/gcd_post_floorplan.v.gz" --project "$PROJECT"
ecc run --project "$PROJECT" --workspace floorplan-2-place-route \
  --from placement --to routing
```

这会将 DEF/网表复制到新 workspace 的 `origin/`，从 placement 运行至 routing，不会重新运行 post-floorplan；`placement`、`routing` 是新建范围时可用的别名。`ecc project set` 修改的是项目级 `ecc.toml`，也会影响之后新建的 workspace。若这两个字段原来没有设置，在新 workspace 创建后执行 `ecc project unset design.def --project "$PROJECT"` 和 `ecc project unset design.netlist --project "$PROJECT"` 可恢复原先的项目入口。

入口文件按首步要求校验：Synthesis 要 `rtl`；post_route_lec 要 `netlist` 和 `golden_netlist`；pre_floorplan 要 `netlist`；macro_placement、post_floorplan、preplace、place、diff_sizing、CTS、legalization、timing optimization、route、filler、RCX、DRC、LVS 和 Harden 要 `def` 和 `netlist`；STA 要 `def`、`netlist`、`spef`；`sdc` 可选。antenna_check 与 emir 需要 `def` 和 `netlist`，emir 还依赖上游电网和功耗数据。power_analysis 需要 `def`、`netlist` 和 `spef`。缺什么会明确报错：

```console
$ ecc run --from cts --to routing
[error]
  step_input_missing step_input_missing: cts requires design.def
  step_input_missing step_input_missing: cts requires design.netlist
rc=1
```

> **步骤名怎么写**：`ecc status`/`ecc log` 展示的是小写展示名（如 `placement`、`timing_optimization`）。对已有 workspace，`--from`/`--only`/`--to` 必须使用 `home/flow.json` 里的精确持久化名（如 `placement`、`cts`、`timing_optimization`）；只有在同时给出 `--from` 和 `--to` 新建范围 workspace 时，才会归一化 `placement`、`routing` 等小写别名。不匹配时报 `unknown_step` 并列出当前操作的可用名，照抄即可：
>
> ```console
> $ ecc run --workspace default --only placemen   # 拼错了：不是持久化步骤名
> [error]
>   unknown_step unknown step 'placemen'; available steps: Synthesis, lec@synthesis, pre_floorplan,
>   macro_placement, post_floorplan, preplace, place, diff_sizing, CTS, legalization,
>   Timing optimization, route, filler, lvs, drc, antenna_check, post_route_lec, RCX, sta,
>   power_analysis, emir, Harden
> ```

### 6.4 查看某步实际生效的配置

```bash
ecc config placement    # 该步在 workspace config/ 下实际用的配置文件
ecc config --plain      # 项目级配置（键值 + 解析后绝对路径）
```

### 6.5 手动摆放宏单元（含硬宏的设计）

GCD 没有硬宏。对于含 SRAM 或模拟硬宏的设计，第 4 步默认使用原生 C++ iFP 在 CPU 上进行考虑设计规则（DRC）的解析式宏摆放，无需 GPU 或 DreamPlace。要使用 DreamPlace，可在 `ecc.toml` 的 `[params]` 下设置 `macro.engine = "dreamplace"`。两种引擎都将位置写入 `config/macro_location.tcl`。

若要让 SRAM 阵列贴近数据通路，可以通过 Chip Viewer、`ecc.toml` 或以下命令设置 `macro.placements`。列表非空时会跳过自动摆放，`post_floorplan` 使用配置的 halo 和阻挡设置。

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0    # 新增/更新一个宏的位置（µm，upsert）
ecc macro set u_ram1 --x 150 --y 20.5 --orient MY   # 方向：R0/R90/R180/R270/MX/MY/MX90/MY90
ecc macro show                                      # 查看已设置的摆放与生成的 Tcl 路径
ecc macro remove u_ram0                             # 删除一条
```

按用途选一种方式：

- **开跑前定好位置**（项目级）：直接 `ecc macro set ...`——写入 `ecc.toml` 的 `[params.macro]`，之后新建的 workspace（`ecc run` / `--overwrite` / `ecc workspace refresh`）都会按它渲染 `config/macro_location.tcl`；
- **在已有 workspace 上调整**：加 `--workspace default`——Tcl 立即重生成，`macro_placement` 及其后缀标记为待重跑；随后 `ecc run --workspace default` 从 `macro_placement` 续跑：跳过自动宏摆放，`post_floorplan` 按文件把宏以 `fixed` 提交，place 及之后的步骤全部重跑。

```bash
ecc macro set u_ram0 --x 120.0 --y 80.0 --orient MY --workspace default
ecc run --workspace default
```

列表必须覆盖设计中的**全部**硬宏且实例名真实存在，否则 `post_floorplan` 按缺失实例名失败。命令细节见[用户指南 §9.5](ecc-user-guide.cn.md#95-macro--手动宏单元摆放)，三阶段 floorplan 与交接文件格式见 [floorplan-flow.cn.md](floorplan-flow.cn.md)。

## 7. 调参优化 PPA 实战

PPA 指 **P**erformance（时序性能）、**P**ower（功耗）、**A**rea（面积）。后端优化的本质是在三者之间权衡：提高目标频率通常带来更大面积与功耗；提高利用率缩小芯片但加剧布线拥挤。本节给出一套可以直接照抄的迭代套路：**固定基线 → 一次只改一个参数 → 新开 workspace 跑 → 用 QoR 报告和快照对比 → 决定去留**。

### 7.1 第一步：固定基线

优化前先记录现状。§4 跑完的 `default` 就是基线：

```bash
mkdir -p comparisons
ecc report qor      # 当前总分与五维（timing/interconnect/area/power/robustness）
ecc report summary  # 文本总结：面积 / 时序 / 功耗分区
ecc report snapshot --workspace default -o comparisons/before.json   # 冻结对比基线
```

快照是 `home/engineering-snapshot.json` 的只读拷贝，保存已提交的运行事实；对比的两端各存一份（保存时机见[用户指南 §12.5](ecc-user-guide.cn.md)，建议在 workspace 空闲时保存）。

### 7.2 参数旋钮速查：改什么、影响什么

常用参数与 PPA 维度的对应（默认值在括号内；完整清单 `ecc param list --all`，单个参数的类型、范围与写入位置 `ecc param show KEY`）：

| 优化目标 | 先看这些参数 | 权衡 |
|---|---|---|
| 时序（P） | `design.frequency_mhz`（100.0）目标频率；时钟树 `cts.max_fanout`（32）、`cts.skew_bound`（0.08 ns）、`cts.max_buf_tran`（0.5 ns）、`cts.routing_layer`（[4,5]）；`route.top_layer`（MET5，更高层金属 RC 更低） | 提频 → 综合与时序压力增大，面积功耗通常变差；时钟树约束更紧 → buffer 更多、插入延迟与功耗上升 |
| 面积（A） | `floorplan.core_util`（0.4）核利用率；`floorplan.aspect_ratio`（1.0）与 `floorplan.core_margin`（[2,2] µm）；`place.target_density`（0.4）布局密度 | 利用率/密度更高 → die 更小，但布线拥挤、时序与 DRC 风险上升 |
| 功耗（W） | 无独立旋钮，主要由目标频率与时钟结构间接决定：`design.frequency_mhz`、`cts.*` buffer 策略 | 想让 QoR 给功耗打分，可用 `ecc param set qor.power_budget_w 0.5 --workspace NAME` 申报预算（单位瓦，见 [QoR 参考手册 §8](ecc-qor-ref.cn.md)） |
| 可布线性 | `place.cell_padding_sites`（1，site 宽度倍数）、`place.routability_opt_flag`（1）、`route.top_layer`（可用层越高资源越多） | padding 越大 → 布线越容易、面积越大 |

参数值超出允许范围会直接被 `invalid_value` 拒绝且什么都不写，所以可以放心尝试。

### 7.3 标准循环：改一个参数 → 新 workspace → 对比

以「压缩面积」为例——提高利用率与布局密度，其余全部不动：

```bash
# ① 新开实验 workspace：--set 只记录在这次创建里，不动 ecc.toml、不动 default
ecc run --workspace exp-area --preset rtl2gds \
  --set floorplan.core_util=0.6 --set placement:place.target_density=0.45

# ② 分别看两个 workspace 的 QoR
ecc report qor --workspace default
ecc report qor --workspace exp-area --compare default

# ③ 数值对比：保存实验快照，与 7.1 的基线比较
ecc report snapshot --workspace exp-area -o comparisons/after-area.json
ecc compare run --baseline comparisons/before.json --current comparisons/after-area.json
```

`compare run` 会逐指标给出前后值、delta 与趋势（输出为示例骨架，数值以实际运行结果为准）：

```console
$ ecc compare run --baseline comparisons/before.json --current comparisons/after-area.json
[run_comparison]
  overall : ...
  counts  : improved=... regressed=... unchanged=... unknown=...
  ...     # steps / metrics / qor / parameter_changes 逐段展开
```

怎么读：

- 只有注册表定义了方向的指标才会判 improved/regressed（面积类越小越好、slack 类越大越好）；未知方向的只给 delta；
- `overall` 只汇总数值指标与 QoR 分数趋势，**不等于签核结论**——面积改善但 DRC 从 0 变非 0 就是倒退，签核状态始终以 `ecc signoff check` 为准；
- 只重跑了半段 flow 时部分指标为 unknown，这是诚实行为，不是错误。

胜出的实验这样保留：继续使用 `--workspace exp-area`，或把它定为项目对比基线（`ecc project baseline exp-area`，后续 QoR 对比以它为准）；失败的实验用 `ecc workspace delete exp-area` 清掉即可。

### 7.4 已有 workspace 的便宜改法：局部参数 + 续跑

不想整链重建时，用 workspace 局部参数——只让参数所属步骤及其后缀失效：

```bash
ecc param set placement:place.target_density 0.50 --workspace exp-area   # 只失效 placement 及其后缀
ecc run --workspace exp-area                                    # 从 placement 续跑
ecc param diff --workspace exp-area                             # 当前覆盖 vs 创建时取值
ecc param unset placement:place.target_density --workspace exp-area      # 不满意就恢复原值
```

失效范围由参数决定（`param set` 的输出会列出 `invalidated_steps`）：`placement:place.target_density` 这类按步骤参数从键中的步骤起失效（便宜，只重跑物理后半段）；workspace 级参数从读取其任一目标配置的最早 flow 步骤起失效（`route.bottom_layer` 还会写入 floorplan 的 db 配置，因此从 pre_floorplan 起失效；iFP 读取 `route.top_layer` 来保护宏，因此本流程从 macro_placement 起失效）；`design.frequency_mhz` 从 Synthesis 起失效（整链重跑，最贵，改它建议直接开新 workspace）。

### 7.5 从 QoR 报告找下一个旋钮

`ecc report qor` 生成的文本报告（`<workspace>/signoff/<design>_qor_report.txt`）除了总分，还包含**确定性诊断**和**按优先级排序的干预假设**——不确定下一步改什么时，先读它：

- 遇到 setup 违例时，核对 `design.frequency_mhz`、`cts.skew_bound` 和实际违例路径。
- `area` 维度低 → `floorplan.core_util`、`place.target_density`；
- 遇到 DRC 或拥塞问题时，核对热点、布线后的分层溢出和独立 DRC 总数。单条 DRC 或早期告警不足以判定需要扩面积。
- 想看单步细节：`ecc report step placement --section analysis`（该步全部指标）、`ecc report step drc --section analysis`（DRC 计数与质量门禁）。

评分权重档案（`balanced` / `timing_critical` / `low_power` / `area_optimized`）、公式与 JSON 契约见 [QoR 参考手册](ecc-qor-ref.cn.md)。

用 `ecc param show KEY --json` 检查参数的原生支持和最早影响步骤。想用本项目已有工作区的实测结果规划下一轮实验，先看[项目调优](project-tuning.md)。运行 `ecc report tuning` 可比较 PPA、查看步骤耗时和内存。这里的 `--set` 仅预览变更范围和成本。

### 7.6 批量扫描：sweep（进阶）

同一个参数想一次试多个取值，用 sweep——它为每个候选建隔离 workspace，不动基线：

```bash
ecc sweep create --name density --param placement:place.target_density=0.30,0.45,0.60
ecc sweep run --name density            # 依次执行，可续跑；--max-candidates N 先冒烟前 N 个
ecc sweep compare --name density        # 表格对比全部候选
ecc explore rank --name density         # passed 优先、QoR 降序排名
```

计划与结果 schema、排序与提升规则见[用户指南 §11.5](ecc-user-guide.cn.md)与 [Sweep 参考手册](ecc-sweep-ref.cn.md)。

### 7.7 新手避坑

- **一次只改一个参数**，否则 compare 结果无法归因；多参数联合探索交给 §7.6 的 sweep；
- `ecc run --set` 只在**新建** workspace 时生效（看到 `set_requires_fresh_run` 就是这个原因）；改已有 workspace 用 `ecc param set ... --workspace` 或 `--overwrite`；
- PPA 是权衡，单项变好不等于整体变好：综合判断以 `ecc report qor` + `ecc signoff check` 为准；
- 不要手工编辑 workspace 里的生成物（`config/*.json`、`macro_location.tcl`）——重跑会被覆盖，或触发 `derived_configs_modified`；一切改动走 `ecc param` / `ecc macro` / `ecc.toml`。

## 8. 常见问题

| 症状 | 原因 | 处理 |
|---|---|---|
| `ecc: command not found` | 当前终端没有命令入口 | 使用 `ecosup exec --profile cli -- ecc version --json`，或重新定义第 2.1 节的 Bash 函数 |
| `[error] env_not_ready`（run 时） | 缺少流程所需工具 | 运行 `ecc doctor` 并按第 2.1 节核对受管环境，手动安装按第 2.3 节配置 |
| `[error] run_exists` | workspace 目录已存在但不是有效 ECC workspace | `ecc run --overwrite`，或换 `--workspace NAME`。注意：**跑完再执行 `ecc run` 不会报这个错**——已成功时是 no_op，中断时自动续跑 |
| `[error] workspace_required` | 项目里有多个活跃 workspace，没指明用哪个 | 按报错列出的名称传 `--workspace NAME` |
| `[error] unknown_step` | 已有 workspace 的选择器没有精确匹配持久化名，或新建范围的边界名既不是持久化名也不是别名 | 照抄报错列出的可用步骤名；详见 §6.3 的「步骤名怎么写」 |
| `[error] set_requires_fresh_run` | 对已有 workspace 用 `--set` | `--set` 只在新建时生效；改用 `--overwrite` 或新 `--workspace` |
| `[error] derived_configs_modified` | `workspace refresh` 发现受管 JSON 或 `macro_location.tcl` 在上次派生后被改过 | 通过 `ecc param`/`ecc macro`/`ecc.toml` 保留修改，或加 `--force` 明确丢弃 |
| run 汇总带 `warning: ecc.toml values override different project.json base values`（`config_layer_diverged`） | `ecc.toml` 与首次运行记录到 `project.json` 的基线实际不一致：`pdk.root` 解析到了与首次运行不同的 PDK（如环境变量改指向），或 `flow.preset` 与 workspace 声明的范围不一致（如用 `--preset synthesis_lec` 建的 workspace 配 `rtl2gds` 的 ecc.toml） | 不影响执行结果，可忽略；对齐两边即消失（`ecc pdk set-root` 或修正 `flow.preset`） |
| `[error] signoff_incomplete`（export 时） | 必需交付物缺失（如某步失败） | `ecc signoff inspect` 看 blocked 项；`ecc status`/`ecc log` 排查失败步骤后重跑 |
| `ecc check` 报 `pdk.root is required` | 未找到 PDK | `ecc pdk set-root <路径>` 或设 `ECC_PDK_ROOT` |
| PDK Liberty 缺失 | 9T 资源不全 | 用 `ecc pdk show` 核对路径。签名快照可用 `ecosup pdk add standard`，源码 PDK 按第 2.3 节解包 |
| 下载超时 | 网络受限 | 用可用的可信镜像重新解析签名计划，核对摘要后再安装，或按第 2.3 节手动配置 |
| doctor 显示 `sizer: fail` | 必需的 Sizer 组件未安装 | `ecc doctor` 返回非零。完整 `rtl2gds` 链含 Timing optimization 步骤，运行前应安装 Sizer。按 remediation 提示源码构建 |
| synthesis 日志报 `yosys slang frontend check failed` | yosys 无 slang 前端 | 换 OSS CAD Suite ≥ v0.67 的 yosys，`ecc log synthesis` 排查 |
| synthesis 在 DFFLIBMAP 报 `uncaught exception during Yosys command invoked from TCL` 后退出 | 当前 shell 未加载 ecc 环境（如非交互终端），ecc 回落到系统 PATH 里的旧版 yosys（解析 ics55 liberty 会直接崩溃，异常详情被 TCL 吞掉） | 用 `ecc doctor` 核对实际 Yosys 路径。受管环境使用第 2.1 节的入口，手动安装检查 `CHIPCOMPILER_OSS_CAD_DIR` |
| placement 报 `ImportError: libxcb.so.1` | 极简系统缺少 DreamPlace draw_place 模块依赖的 X11 客户端库 | 安装 libxcb（Debian/Ubuntu：`apt install libxcb1`）后重跑，flow 会从失败步骤断点续跑 |

## 9. 下一步

- 换你自己的设计：改 `ecc.toml` 的 `top`/`rtl`/`clock_port`/`frequency_mhz`，多文件用 [filelist](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/README.md#using-filelist)；
- 了解 preset 差异：`rtl2gds`（完整 22 步综合到 Harden 链；综合级 LEC 不在链路中——用 `insert_steps = ["lec@synthesis"]` 插入）、`syn_sta`（仅综合）、`synthesis_lec`（Synthesis + 插入的 `lec@synthesis` SEC 检查，两步）；
- PPA 优化循环与批量扫描见 §7，深入阅读 [QoR 参考手册](ecc-qor-ref.cn.md)与 [Sweep 参考手册](ecc-sweep-ref.cn.md)；
- 全部命令细节见 **[ECC CLI 用户指南](ecc-user-guide.cn.md)**（终端：`ecc doc ug --lang cn`）；CLI 扩展开发见 [development.cn.md](https://github.com/openecos-projects/ecc/blob/main/docs/development.cn.md#扩展-cli)；
- 用 Python API 直接编排 flow（`EngineFlow`）见 [examples/gcd/ics55flow.py](https://github.com/openecos-projects/ecc/blob/main/docs/examples/gcd/ics55flow.py)。

---

*请以本次 ICS55 v2 运行生成的报告评估物理设计结果。*
