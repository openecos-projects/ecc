# ECC CLI 用户指南（当前支持的全部命令）

`ecc` 是 ECOS Chip Compiler 的项目制命令行入口，覆盖 RTL-to-GDS 流水的建项、校验、运行、状态/日志/配置查询、参数管理、签核与报告。本文对应当前源码，命令输出包括实际运行结果和标注的示例。

- 源码位置：[chipcompiler/cli/](https://github.com/openecos-projects/ecc/tree/main/chipcompiler/cli/)
- 命令扩展开发方式见 [development.cn.md](https://github.com/openecos-projects/ecc/blob/main/docs/development.cn.md#扩展-cli)

## 0. 调用方式

### 使用已签名的 9T 快照

以下命令适用于 Linux x86_64（glibc ≥ 2.34、fontconfig、libxcb）。使用已通过独立可信渠道核验
发行版和根公钥的 [ecosup](https://github.com/openecos-projects/ecos-installer)。
先向发行方确认可用的签名 9T 快照、完整 SHA-256 和对应的 ECC 提交号。
如果还没有可信客户端或匹配的快照，请使用[源码构建方法](https://github.com/openecos-projects/ecc/blob/main/README.cn.md#源码构建)。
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

### 预编译 CLI 包（手动安装）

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

手动安装还需要配套的 Yosys、Sizer、Kepler Formal 和 9T 资源。
参照[教程第 2.3 节](ecc-tutorial.cn.md) 配置后运行 `ecc pdk verify --profile standard` 和 `ecc doctor`。

> 注：`ecc` 的项目定位默认取当前目录（`ecc.toml` 所在处），所以「任意文件夹启动」是常态用法；在其他目录操作项目时加 `--project <dir>` 即可。

**目录默认值：** 在项目根目录可省略 `--project`；在受管 workspace 根目录，可省略
`--project` 和 `--workspace`，CLI 通过父级项目清单选中当前工作区的登记 ID，
不以目录 basename 替代登记名称。显式参数优先，项目根目录的多工作区选择仍需
`--workspace`。外部工作区请用 `--project` 指定归属；没有归属项目信息的独立
工作区可直接运行 `status` 等工作区命令，但项目级报告需要真实项目清单。
只自动识别根目录，不把任意项目子目录当工作区，也不全局搜索项目。

注意：`param`、`macro` 等同时支持项目和工作区作用域的命令，在工作区根目录默认
操作当前工作区；要操作项目级设置，请在项目根目录执行。`process` 的
`--workspace` 也可在工作区内省略，`cancel` 仍要求 `--run-id`。
创建、导入、删除等生命周期操作的显式位置参数保持不变（`workspace fork` 在终端中询问 SOURCE 与 TARGET）。

### 源码运行

```bash
# Nix（ecc 仓库内）
nix run . -- --help

# uv 开发环境（ecc 仓库内）
uv run ecc --help
```

## 1. 通用约定

- 全局：`ecc --version`（单行版本号）、`ecc --help`。
- 项目定位：大多数项目命令默认使用当前目录。`area-estimate` 和 `timing-estimate` 必须指定 `--project DIR`。`--workspace <路径指定>` 可以是受工具管理的非空简单文件夹路径，也可以是完整绝对路径。flow 含 Sizer 步骤（`preplace`、`timing_optimization`；默认的 `rtl2gds` 链两者都有）的 workspace，其路径不能包含空白字符，项目目录和 workspace 名称都算在内：Sizer 读不了这样的路径，因此创建 workspace 会以 `workspace_path_whitespace` 被拒绝，`ecc check` 会提前给出警告；不含这些步骤的 flow（`syn_sta`）不受此限制。名称继续使用项目内的 `<project>/<workspace-id>` 布局；绝对路径创建或选择项目外 workspace，新路径默认以目录 basename 作为 workspace ID，已登记路径沿用清单中的 ID。新项目裸执行 `ecc run` 创建 `default`；只有一个活跃 workspace 时自动选择，多个活跃 workspace 时必须指定 `--workspace`。命名 workspace 会在创建文件前登记到 `project.json`。遗留的 `runs/` 项目不再迁移，请新建项目与 workspace。每个项目只有一个 `ecc.toml`；创建时会把声明的输入复制到各 workspace 的 `origin/`。
- 结构化输出：`init`、`check`、`run`、`status`、`log`、`config`、`doctor`、`rtl`、`param`、`macro`、`pdk`、`project`、`workspace`、`process`、`flow`、`signoff`、`report`、`compare`、`edit`、`defview`、`chipview`、`gdsview` 在相应命令中支持 `--plain`，缺省为人类可读 TEXT。实验命令组没有统一的输出开关：`sweep create/list/run/verify`、`explore rank/promote` 和 `reproducible export` 直接输出 JSON；`sweep compare`、`reproducible report` 和 `diagnose run` 默认 TEXT、可用 `--json` 切换；`sweep show` 与 `reproducible inspect/verify` 始终输出 JSON（其 `--json` 选项可传但不会改变结果）；`explore export` 输出所选 JSON/CSV/Markdown 内容，提供 `--output` 时只输出一行 JSON 状态。这些命令组均不支持 `--plain`。
- `--plain` 记录里的值：布尔值写作 `true` / `false`；列表和映射写作 JSON（去掉 shell 风格的引号之后例如 `invalidated_steps='["place", "route"]'`），脚本用 JSON 解析器解析，不要求值。含有空白、`=`、`"` 或 `\` 的值用双引号包裹，并使用 `\"`、`\\`、`\n`、`\r`、`\t` 转义。
- 退出码：成功 0；业务失败 1（错误记录形如 `[error] error=<机器可读错误码>`）。完整注册表：

| 退出码 | 含义 | 触发者 |
|---|---|---|
| 0 | 成功（含建议性检查返回 blocked/attention、`no_op` 的 run、空结果的只读查询） | 全部命令 |
| 1 | 业务失败：校验、状态或执行错误，stdout/stderr 带机器可读 error 记录 | 全部命令 |
| 2 | 用法错误：参数缺失/非法取值、`--plain` 与 `--json` 同时使用、未知 topic/profile/flow 名 | 全部命令 |
| 6 | 只读质量门禁的必需项失败 | `signoff check`、`sweep verify`、`diagnose run`、`reproducible verify` |
| 7 | 至少一个必需门禁为 `unknown` 且没有门禁失败，或没有产生经核验的 Pareto 前沿 | `signoff check`、`explore promote --pareto` |
| 20 | `workspace_busy`：目标 workspace 被占用且未传 `--no-wait` | 变更类命令 |
| 21 | `revision_conflict`：`--expected-revision` 与 manifest revision 不一致 | 校验版本的变更命令 |
| 22 | `process_not_found`：登记的运行进程已失效且无存活进程持有 workspace 锁 | `ecc process` 组 |
| 23 | 契约不兼容（保留值：CLI 自身不发射，由 GUI 侧契约门禁在 runtime/CLI 契约不受支持时使用） | — |
- 步骤名即 `home/flow.json` 中记录的 flow 步骤名，`ecc status` / `ecc log` / `ecc report step` 的输出与入参都用同一套名字：`synthesis / pre_floorplan / macro_placement / post_floorplan / preplace / placement / diff_opt / diff_sizing / cts / legalization / timing_optimization / routing / filler / lvs / drc / antenna_check / post_route_lec / rcx / sta / power_analysis / emir / harden`。命令也接受别名（`synth`、`place`、`route`、`timingopt`、`antenna`、`postlec` 等）并归一化为这些名字。插入的 LEC（`[flow] insert_steps`）命名为 `lec@<step>`（`lec@synthesis`、`lec@timing_optimization`）。
  拼错时返回 `unknown_step` 并列出全部可用步骤名，照抄即可。

### 1.1 当前目录默认选择

#### 基本用法

```bash
cd /path/to/project
ecc report project
ecc status --workspace trial_a

cd /path/to/project/trial_a
ecc status
ecc log
ecc report step drc --section analysis
ecc report project --json
ecc report snapshot -o /path/to/comparisons/before.json
```

项目根目录执行时，所有已有 `--project` 选项仍默认当前目录。工作区根目录执行时，
具有 `--workspace` 选择器的命令默认选择当前工作区，同时识别其所属父级项目。
登记 ID 可与实际目录名不同，以 project.json 的路径匹配为准。

#### 优先级与边界

1. 显式 `--project` 与 `--workspace` 保留优先级，绝不替换显式工作区名称或路径。
2. 项目根目录中，不依据目录名猜工作区；保留一个活动工作区自动选择、多工作区
   需显式选择的既有行为。process 原来要求显式选择，只有在当前工作区中才默认。
3. 工作区根目录中，通过最近父级 project.json/ecc.toml 识别项目；受管工作区
   通过清单的完整路径匹配，未运行、缺少 flow 的已声明工作区同样可定位。
4. 工作区外部存放时，用 `--project /owner/project` 匹配当前目录与登记工作区。
   不遍历其他项目或维护全局项目搜索数据库。
5. 独立工作区存在 home/flow.json、home/params.toml、snapshot 或 legacy 参数标记
   时，可将当前完整路径用于 workspace-consuming 命令；无归属项目就不声称能
   生成项目级报告。只读命令不会自动登记工作区或创建项目。
6. 任意项目子目录不自动当工作区；本版不支持从工作区的 home/output 子目录向上
   猜测选择。需要显式参数或回到项目/工作区根目录。
7. 项目 metadata 损坏时明确失败，不通过推导选择绕过 manifest 校验。
8. 相对显式路径仍以进程当前目录为基准；推导项目不会改变 --output 等路径基准。

#### 作用域与安全

`param set/unset/apply/list/show/diff` 和 macro 等支持项目/工作区作用域的命令，
在工作区中省略 --workspace 等价于选中该工作区，不再意外操作项目级设置。
要操作项目级参数或 macro 设置，请在项目根目录执行相应命令。

`process inspect/cancel/reconcile` 的 --workspace 可在工作区中省略；cancel 的
--run-id 仍是必需的安全参数。显式绝对工作区路径解析为其登记 ID 后交给 process API。

workspace create/import/delete/fork/archive/reset-flow 等的显式位置参数不属于
可省略的 --workspace 选择器，保持不变；ecc init 的当前目录语义也保持不变。

#### 实现与验证契约

`resolve_current_location(project, workspace, workspace_supported=...)` 只读推导位置。
共享 invocation 的 `apply_location_defaults(input)` 返回类型相同的不可变 input，
将项目和工作区默认值同步交给 context 与 handler。param list 在推导后选择 renderer，
保证 workspace plain 输出仍为严格关联行记录，而不是误用静态 catalog 格式。

默认值重复应用保持幂等，不修改 manifest、workspace 状态、配置或文件。

用 `ecc --help` 查看命令列表，用 `ecc <command> --help` 查看选项。命令索引见 §1.7。

## 1.5. doc — 在终端阅读内置指南

`ecc doc` 将随包内置的 CLI 指南直接渲染到终端，因此在打包安装（无源码、无文档目录）的环境中也能离线查阅完整参考。

```bash
ecc doc config              # 完整配置参考（渲染输出）
ecc doc ug --lang cn        # 本指南的中文版
ecc doc config --plain      # 原始 markdown，逐字节输出
ecc doc tutorial
ecc doc tuning --lang cn    # 用本项目的工作区记录规划下一轮实验
```

- 主题有 `config`（配置参考）、`ug`（用户指南）、`tutorial`（教程）和 `tuning`（项目调优）。`--lang` 选择 `en`（默认）或 `cn`。
- 终端下渲染输出带高亮并进入分页器翻阅（`$PAGER`，回退到 `less`/`more`；未设置 `LESS` 时默认 `LESS=FRX`，保证 `less` 下颜色生效）；管道场景全量直出、不带颜色。
- 非法的主题/语言取值由参数校验拒绝（退出码 2）。
- 管道输出保留 unicode 渲染版式；`--plain` 原样输出原始 markdown，适合脚本处理。

## 1.6. Shell 补全

`ecc` 内置 bash、zsh、fish、powershell 的 Shell 补全。打印激活脚本并加载到当前会话：

```bash
eval "$(ecc --show-completion)"     # 自动探测当前 shell
```

- 把该行写入 `~/.zshrc` / `~/.bashrc`（或 home-manager 的 `initExtra`）即可永久启用。zsh 需要先初始化 `compinit`。
- 在 NixOS 等声明式管理的环境中，请用上面的 `eval` 方式而不是 `--install-completion`：后者会原地改写 `~/.zshrc` / `~/.bashrc`，对只读 rc 符号链接会失败，且与 home-manager 冲突。
- `ecc flow status` / `ecc flow edit` 的 `--enable`/`--disable` 以及 `ecc run --from/--to/--only` 可补全 flow 步骤名。

## 1.7. 命令总索引

全部命令与子命令一览（语义、选项与样例见对应章节；`--project`/`--workspace`/`--plain`/`--json` 等公共选择器约定见 §1 与 §1.1）：

| 命令 | 用途 | 章节 |
|---|---|---|
| `ecc version` | 查看运行时、组件与工具版本（`--json` 输出机器可读契约） | §2 |
| `ecc doc TOPIC` | 终端阅读内置指南（`config` / `ug` / `tutorial` / `tuning`） | §1.5 |
| `ecc gdsview` | 在 KLayout 中打开 workspace step 的 GDS | §13 |
| `ecc defview` | 从 DEF 或 DEF.GZ 生成几何数据 | §13.5 |
| `ecc chipview` | 打开 workspace step 的 geometry snapshot | §14 |
| `ecc fe ...` | 运行 ECC-FE RTL 前端；参数原样交给 `ecc-fe` | §14.5 |
| `ecc init NAME` | 创建项目骨架 | §3 |
| `ecc check` | 校验项目配置、RTL 源与 PDK 内容 | §4 |
| `ecc run` | 执行 flow（新建/续跑/范围/单步，项目与 workspace 模式） | §5 |
| `ecc workspace list` | 查看清单中所有工作区的当前状态 | §6 |
| `ecc status` | run 与步骤进度速查 | §6 |
| `ecc log [STEP]` | 列出或查看日志 | §7 |
| `ecc config [STEP]` | 查看解析后的项目/步骤配置 | §8 |
| `ecc doctor` | 环境体检 | §4 |
| `ecc check-update` | 检查是否有更新的 nightly 构建 | §2.5 |
| `ecc capabilities` | 列出已发现的工具适配器与流程 | §4.5 |
| `ecc area-estimate` | 用 Yosys 估算映射后的标准单元面积 | §4.5 |
| `ecc timing-estimate` | 测量映射面积和零线负载综合后时序 | §4.5 |
| `ecc receipt` | 汇总已有实验证据 | §6.6 |
| `ecc repro` | 在隔离环境中复现已隔离的尝试 | §6.6 |
| `ecc edit inspect / show / verify / apply / export / reset / pdn / net` | 查看和编辑版图走线与过孔 | §13.6 |
| `ecc rtl import` | 把 RTL/filelist 导入项目 `rtl/` | §8.5 |
| `ecc param edit / apply / list / show / set / unset / diff` | 参数管理（项目/工作区双作用域）；`edit` 在终端中编辑 | §9 |
| `ecc flow list / show / validate / status / edit` | 查看与校验已注册 flow；检查并选择项目要运行的步骤（`skip_steps`） | §8.6 |
| `ecc macro set / remove / import / show` | 手工宏单元摆放 | §9.5 |
| `ecc pdk set-root / show / verify / inspect / unset` | PDK 路径配置与内容校验 | §10 |
| `ecc project apply / baseline / reconcile / set / unset / add / remove / show / doctor` | 编辑 `ecc.toml` 声明、选 QoR 基线、清单健康检查 | §8.5 |
| `ecc process inspect / cancel / reconcile` | 运行进程的查看/取消/恢复 | §6.5 |
| `ecc workspace list / check / repair / execution / create / import / fork / archive / delete / reset-flow / refresh / reconcile-deletes` | workspace 生命周期管理；`fork` 从某一步骤延续已有 workspace | §8.5 |
| `ecc signoff inspect / check / export` | 签核就绪度、质量门禁、导出签核包 | §11 |
| `ecc report summary / qor / checklist / step / snapshot / project` | 设计总结、QoR 计分、清单、单步证据、快照、项目矩阵 | §12 |
| `ecc report tuning` | 比较实测 PPA 并预览参数变化 | §12.8 |
| `ecc compare run` | 比较两份 Engineering Snapshot | §12.6 |
| `ecc reproducible export / inspect / verify / report` | 可复现证据包的导出/查看/校验/汇总 | §11.5 |
| `ecc sweep create / show / list / run / compare / verify` | 确定性参数扫描 | §11.5 |
| `ecc explore rank / export / promote` | 候选排序、导出与提升 | §11.5 |
| `ecc diagnose run` | 工作区诊断与恢复建议 | §11.5 |

## 2. version — 查看版本

```bash
ecc version           # 文本
ecc version --json    # 版本与 CLI 契约的 JSON
ecc --version         # 仅一行 ecc 版本
```

前四行是捆绑组件元数据（Python 包版本）。`yosys` / `sizer` / `klayout`
三行按流程运行时相同的方式从当前环境解析，显示工具二进制自身的版本；
工具缺失时显示 `not installed`，无法查询版本时显示 `unknown`。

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

`--json` 仅输出 ADR-D7 兼容性契约的七个字段。查看工具版本请运行 `ecc version`。
下方是没有构建信息的本地包示例。验收发行包时，`commit` 必须与发行方公布的提交号一致。

```console
$ ecc version --json
{"schema_version": 2, "version": "0.1.0a12", "commit": "unknown", "cli_protocol_version": 2, "workspace_schema_version": 3, "pdk_schema": "ics55-v2", "supported_pdk_profiles": ["ics55-9t-lite", "ics55-9t-standard", "ics55-9t-full"]}
```

## 2.5. check-update — 检查 nightly 更新

```bash
ecc check-update [--plain]
```

将当前构建身份与最新发布的 nightly 比较。稳定版公开 CLI 只提供 `--plain`；桌面版另有隐藏的 `--json` 选项，不属于公开 CLI 契约。`status` 取值为 `update_available`、`up_to_date` 或 `unknown`。网络或 release 元数据失败会降级为 `unknown` 并返回退出码 `0`，因此离线更新检查不会中断自动化流程。

```console
$ ecc check-update --plain
schema_version=1 status=update_available current_version=0.1.0a12 ...
```

## 3. init — 创建项目

```bash
ecc init <NAME> [--project-name TEXT] [--design-name TEXT] [--example gcd] [--plain]
```

`ecc init gcd --example gcd` 会写入 `rtl/gcd.v`，并自动登记为项目的 RTL 输入。
下文的空白项目示例没有使用 `--example`。

要在 `project.json` 中登记旧版 MPC 套件，请同时提供 `--mpc-resource-id`、
`--mpc-display-name`、`--mpc-version`、`--mpc-root` 和 `--mpc-design-index`。
设计索引用于从套件的 `spec/spec.json.in` 中选择设计。

MPC66 用户宏可通过 `--mpc-interface mpc66-v1` 或
`--mpc-contract-version mpc66_v1` 选择。可通过 `--mpc-uid`、`--mpc-cell`
指定 UID 和单元名，也可在 `--mpc-macro-json PATH` 指定的文件中提供。
设置 `--mpc-root` 后，相对宏文件路径以该目录为基准，且必须位于该目录内。
省略宏文件路径时，ECC 依次查找 `macro.json` 和 `macro.json.in`。
宏 JSON 可包含 `uid`、`cell` 和 `interface`，与命令行重复提供的字段必须一致。
`--mpc-resource-id`、`--mpc-display-name` 和 `--mpc-version` 分别默认为
`mpc:mpc-user-kit`、`MPC66 User Kit` 和 `v1`。

```bash
ecc init my-macro --mpc-interface mpc66-v1 --mpc-uid user-1 --mpc-cell my_macro
```

MPC66 项目的主时钟端口是 `clock`。接口包含两个单比特输入 `clock` 和 `reset`、
一个 66 位输入 `io_in`，以及两个 66 位输出 `io_out` 和 `io_oe`。

在 `NAME/` 下生成 `ecc.toml`、`project.json` 和 `timing_constraints_template.tcl`。不再创建空的 RTL 或 SDC 目录；workspace 由首个 `ecc run` 创建：

```console
$ ecc init gcd
[init]
  project: gcd
  status: created
  path: gcd
  check: ecc check --project gcd
  run: ecc run --project gcd
```

`ecc init` 默认选择 `ics55`，将 `pdk.root` 留空。即使初始化时已设置环境变量，
生成的 `ecc.toml` 也不会写入该路径。需要固定目录时，在项目中运行 `ecc pdk set-root DIR`。

```toml
[design]
name = "gcd"
top = "gcd"
rtl = []                # 运行前指定源文件或 filelist
sdc = "timing_constraints_template.tcl"
# 非 RTL 范围可按需声明入口输入：
# netlist = "inputs/gcd.v"
# golden_netlist = "inputs/gcd-golden.v"
# def = "inputs/gcd.def"
# spef = "inputs/gcd.spef"

[pdk]
name = "ics55"           # 使用主线 ICS55 v2（9T）PDK
root = ""                # 留空时按第 10 节说明读取环境变量

[flow]
# preset: rtl2gds | syn_sta | synthesis_lec
preset = "rtl2gds"
# lec_engine: kepler_formal
lec_engine = "kepler_formal"
# Steps the run skips. `ecc flow status` lists the steps and checks a selection;
# `ecc flow edit` picks them in a checkbox list and rewrites this section.
skip_steps = ["diff_opt"]
# 仅在运行时生效：同一阶段内互相独立的步骤，同时最多运行这么多个
# （默认 4；1 表示逐个运行）。见 8.6 节。
max_parallel_steps = 4
```

通过 `ecc project set design.rtl /path/to/filelist.f --project gcd` 指定 RTL。
在时序模板的五组输入中填写时钟与约束，默认主时钟是 `clk`、100 MHz；
`project.json` 由 ECC 自动维护。

## 4. check — 校验项目配置

```bash
ecc check [--project DIR] [--workspace NAME] [--plain]
```

校验 `ecc.toml` 必填项（design/pdk/flow）、PDK 名称与内容（tech LEF/LEF/liberty，以及流程目标中各步骤所需的资源，例如 `filler`、`harden` 需要的 GDS layer map——与 `ecc run` 的 PDK 检查一致），并逐一校验每个声明的 RTL 源文件（源文件缺失即失败）。指定 `--workspace NAME` 时改为按该 workspace 解析出的有效配置校验（应用 manifest 回退与入口层范围），而不是裸项目。不带 `--workspace` 时：项目还没有活动的 workspace 则校验裸项目，只有一个活动 workspace 则自动选中它，有多个则必须指定 `--workspace`（否则报 `workspace_required`）。

显式填写的字段须符合文档规定的 TOML 类型。例如 `design.sdc` 必须是字符串路径。类型错误会让检查失败并阻止新建工作区。

```console
$ ecc check        # PDK 未就绪时
[check]
  fail pdk.root is required
  inspect: ecc check
rc=1

$ ecc check        # 全部就绪后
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

### 环境自检：ecc doctor

`ecc doctor` 一条命令体检全部依赖，共 8 项组件（PDK、yosys、yosys-slang、随包捆绑的 ecc-tools/dreamplace、必需的 Sizer、等价性检查工具 kepler-formal，以及可选的 KLayout），每项给出 pass/fail 与修复建议；只有**必需项**失败才返回非零：

```bash
ecc doctor [--project DIR] [--plain|--json]
```

```console
$ ecc doctor          # 在项目目录内执行，项目外可通过环境变量指定 PDK
[status]
  doctor: environment
  status: attention          # ok=全过 / attention=仅可选项失败(rc=0) / failed=必需项失败(rc=1)
  checked: 8
  failed: 0                  # failed 只统计必需项失败；可选项失败计入 attention
  attention: 1
  run: ecc run
  component: yosys
  status: pass
  detail: ~/.local/oss-cad-suite/bin/yosys
  component: yosys-slang
  status: pass
  detail: read_slang frontend available
  component: ecc-tools       # 其余组件同理：dreamplace / sizer / kepler-formal /
                             # pdk（必需）；klayout（可选）
  ...
```

- `kepler-formal`（必需）：所有 LEC 步骤（插入的 `lec@<step>` 与 post_route_lec）的等价性检查工具。先按 `CHIPCOMPILER_KEPLER_FORMAL_ROOT` 解析（根级 `kepler-formal` wrapper 或 `bin/kepler-formal`），再回退 PATH。
- `klayout`（可选）：其 Python 模块用于兼容旧版 flow 缩略图，GUI 可执行文件
  由 `gdsview` 使用；可通过 `KLAYOUT_BIN` 显式指定，否则从 `PATH` 查找。

`--json` 输出记录数组：首条为汇总，其后每组件一条，字段含 `component`、`status`、`required`、`detail`：

```console
$ ecc doctor --json
[
  {
    "doctor": "environment",
    "status": "ok",
    "checked": 9,
    "failed": 0,
    "attention": 0,
    "run": "ecc run"
  },
  {
    "component": "yosys",
    "status": "pass",
    "required": true,
    "detail": "~/.local/oss-cad-suite/bin/yosys"
  },
  ...
]
```

此外，对新建或 `--overwrite` 的目标，`ecc run` 会按目标 flow 实际步骤的工具映射预检组件（被 `skip_steps` 跳过的步骤不探测其工具）：所有 flow 预检捆绑 ecc-tools；含综合预检 Yosys；含布局/合法化预检 DreamPlace；含 Timing optimization 预检 Sizer（包括 `rtl2gds`）；启用的 LEC 步骤（`post_route_lec`，或用 `[flow] insert_steps` 插入的检查）预检 kepler-formal。这些组件缺失时会以 `env_not_ready` fail-fast：

```console
$ ecc run
[error]
  env_not_ready
  reason: yosys: Yosys executable not found. ...
  preset: rtl2gds
  doctor: ecc doctor
rc=1
```

补充说明：

- `ecc doctor` 在项目中按第 10 节的顺序选择 PDK。项目外可通过 `ECC_PDK_ROOT` 或
  `CHIPCOMPILER_ICS55_PDK_ROOT` 指定目录。项目外两个变量都为空时，`doctor` 跳过 PDK 检查。
- 综合步骤内部仍有 slang fail-fast（日志报 `yosys slang frontend check failed`），事后排查用 `ecc log synthesis`。
- 受管工具缺失时先用 `ecosup doctor --verify-integrity` 检查完整性，按第 0 节核对签名快照后再安装。

### 手动排查清单（无 doctor 时备用）

`ecc check` 只覆盖「项目配置（design/pdk/flow 必填项）+ **PDK 内容**（tech LEF / LEF / liberty）+ 每个声明的 RTL 源文件」，**不检查外部工具**。手动逐项确认：

| 依赖 | 检查命令 | 就绪标志 |
|---|---|---|
| Python 组件（ecc-tools / dreamplace，随 CLI 捆绑） | `ecc version` | `ecc_tools` / `dreamplace` 显示版本号而非 `unknown` |
| PDK（ics55） | `ecc check` | `status: checked`；liberty 缺失时按 README 执行 `make unzip` |
| Yosys（综合） | `which yosys && yosys -V`，或 `echo $CHIPCOMPILER_OSS_CAD_DIR` | 二者其一可用（优先 `CHIPCOMPILER_OSS_CAD_DIR` 指向 OSS CAD Suite） |
| Yosys slang 前端 | `yosys -Q -T -p "help read_slang"` | 输出**不含** `No such command`（yosys ≥ v0.67 内置；旧版需可加载的 slang 插件） |
| KLayout GUI（仅 `gdsview` 需要） | `KLAYOUT_BIN=/path/to/klayout ecc gdsview --help` 或 `command -v klayout` | 可执行文件可解析；需在桌面会话中运行 |
| Sizer（`ecc doctor` 的必需组件；完整 rtl2gds 链的 Timing optimization 步骤需要） | `which Sizer`；可选 `echo $CHIPCOMPILER_ECC_SIZER_ROOT` | 可执行文件和含 `src/sizer_os.tcl` 的 root 均须可解析；root 可显式设置，或由二进制位置自动发现。新建或 `--overwrite` 的 `rtl2gds` 会在预检检查 Sizer；已有 workspace 或 `--workspace` 重跑不预检，缺失时仍可能在流中段失败 |
| kepler-formal（`ecc doctor` 的必需组件；所选范围启用 LEC/post_route_lec 等价性检查时预检） | `echo $CHIPCOMPILER_KEPLER_FORMAL_ROOT`；`which kepler-formal` | 二者其一可解析出可执行文件（root 下根级 wrapper 或 `bin/kepler-formal`） |

可整体复制的一段自检脚本：

```bash
ecc version                                                     # ① Python 组件
ecc check                                                       # ② 配置 + RTL + PDK
which yosys >/dev/null || [ -x "$CHIPCOMPILER_OSS_CAD_DIR/bin/yosys" ] \
  && echo "yosys: OK" || echo "yosys: 缺失（装 OSS CAD Suite 并 export CHIPCOMPILER_OSS_CAD_DIR）"
yosys -Q -T -p "help read_slang" 2>&1 | grep -q "No such command" \
  && echo "slang 前端: 缺失（需 yosys >= v0.67 或可用的 slang 插件）" \
  || echo "slang 前端: OK"
```

说明：

- 先用 `ecc pdk show` 核对目录和来源，再用 `ecc pdk verify --profile standard` 检查 ICS55 标准档。
- ECC-Tools / DreamPlace 以 Python wheel（`ecc-tools-bin`、`ecc-dreamplace`）形式捆绑在 CLI 包内，正常安装即就绪。

## 4.5. 工具发现与早期估算

`ecc capabilities --json` 列出已发现的适配器、工具能力和流程目录。物理实现前可先做估算。

```bash
ecc area-estimate --project gcd --json
ecc timing-estimate --project gcd --top-paths 10 --json
```

两条命令都必须指定 `--project DIR`，支持 `--top`、`--clock`、`--frequency-mhz` 和 `--output-dir`。
`area-estimate` 使用 Yosys（`fast-estimate-v1`）估算映射后的标准单元面积，不创建工作区。先排除黑盒再采用估算值。
`timing-estimate`（`fast-timing-v1`）还测量零线负载下的综合后时序，支持 `--sdc FILE`。实际布线延迟仍需布线后 STA 验证。

## 5. run — 执行 flow

### 5.1 项目模式（常规）

```bash
ecc run [OPTIONS]
  --project TEXT     项目目录（缺省 cwd）
  --workspace TEXT   创建、选择或续跑 workspace 名称或绝对路径
  --resume           从第一个非成功步骤继续
  --from TEXT        从一个步骤重跑，或与 --to 配对创建范围 workspace
  --to TEXT          有界范围的包含式终点（与 --from 或 --resume 同用）
  --only TEXT        只运行一个已持久化步骤
  --force            强制重跑已成功的 --only 步骤
  --preset TEXT      本次运行的 flow preset 覆盖（不写回 ecc.toml），如 --preset syn_sta
  --overwrite        覆盖已存在的 workspace（仅删除真正的 ECC workspace 目录，含安全校验）
  --set KEY=VALUE    参数覆盖，可重复（如 --set placement:place.target_density=0.65），会记录到 run 的 provenance
  --plain           面向脚本的 key=value 输出
  --json             以 JSON 数组输出记录；失败的运行附带完整的失败记录（§5.4）
  -v, --verbose      终端进度另外显示步骤内每个结束的子阶段，以及失败步骤日志里错误附近的行（§5.4）
```

自动化选项（供 ECOS Studio 与 CI 驱动使用，交互式使用可忽略）：`--expected-revision N`
在 workspace revision 已变化时报 `revision_conflict`（退出码 21）；`--command-id TEXT`
为变更打上幂等/审计标记（用同一个 id 和相同参数重发的命令返回第一次的结果，不会再次执行；
同一个 id 下的不同请求报 `idempotency_conflict`；`--expected-revision` 只有在显式给出时才算
请求的一部分）；`--no-wait` 在 workspace 忙时不等待（直接报错）；
`--run-id`/`--runtime-id` 命名登记的运行进程；`--log-file PATH` 在预检前以受限权限
创建运行日志并把整个 run 的 stdout/stderr 重定向进去。这些选项同样出现在其他变更类
命令上（`param apply`、`macro import`、`workspace …`）；`signoff export` 接受
`--expected-revision` 与 `--no-wait`，但不接受 `--command-id`。以这种方式
登记的 run 用 `ecc process` 控制（§6.5）。

新建或 `--overwrite` 的 workspace 会按以下流程执行：读 `ecc.toml` → 只解析入口步骤所需的设计文件以及 PDK/参数 → 预检所需工具 → 先写入 `project.json` 登记 → `--workspace` 是名称时默认在 `<project>/<workspace 名称>` 创建，是绝对路径时在该完整目录创建 → 将声明的设计输入复制到 `origin/`、写入对应步骤配置并运行 flow。绝对路径必须是完整的项目外目录且父目录已存在；新路径以 basename 作为 workspace ID，已登记路径沿用清单中的 ID。外部目录中已有有效 ECC workspace 时，也可以用同一命令登记并续跑。workspace 不会存放第二份项目输入清单。已有 workspace 按持久化 flow 续跑，不会改写已有输入或步骤配置。`rtl2gds` 是完整步骤链（synthesis→pre_floorplan→macro_placement→post_floorplan→preplace→placement→diff_opt（默认跳过：`[flow] skip_steps` 默认为 `["diff_opt"]`）→diff_sizing→cts→legalization→timing_optimization（sizer）→routing→filler→lvs→drc→antenna_check→post_route_lec（kepler-formal）→rcx→sta→power_analysis→emir→harden，Harden 产出 GDS + Abstract LEF + 时序 LIB；`[flow] insert_steps` 可插入 LEC 检查，其中包括 `lec@synthesis`，见 §8.6）。`antenna_check` 与 `emir` 是 advisory 步骤：分析未完成会记录状态，但不会单独阻断后续 flow。

#### 外部 workspace 路径

当 workspace 必须放在项目目录外时，把完整绝对目录直接作为 `--workspace` 的路径参数。它表示 workspace 的完整目录，不是父目录：

```bash
# 原有行为：在项目下创建并登记 workspace。
ecc run --project /projects/gcd --workspace <project-local-path>

# 在项目外创建并运行受工具管理的 workspace。
ecc run --project /projects/gcd \
  --workspace /data/ecc-runs/gcd/archive

# 登记后按清单中的 ID 选择外部 workspace。
ecc run --project /projects/gcd --workspace archive --resume
ecc status --project /projects/gcd --workspace archive
```

路径必须是绝对路径。`ecc` 只创建最后一级目录，因此父目录必须已存在；已有非空目录必须已经是有效 ECC workspace。项目根目录和 legacy `runs/` 目录是受项目保护目录，包含项目目录的路径也会被拒绝。同一个 workspace ID 不能重新绑定到另一个路径，已登记给其他 ID 的路径也不能重复使用。要登记已有 workspace 但不执行或修改它，请使用 `ecc workspace import`。

`synthesis_lec` preset 运行 Synthesis 及其 RTL 检查 `lec@synthesis`：

```console
$ ecc run --preset synthesis_lec
[workspace]
  workspace id: default
  status: success
  workspace: /tmp/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default

$ ecc run --workspace default          # 已全部成功时再跑一次 → 无事可做（no_op）
[workspace]
  workspace id: default
  status: success
  workspace: /tmp/gcd/default
  inspect: ecc status --workspace default
  log: ecc log --workspace default
```

run 汇总记录会带 `no_op: true`（`--plain` 输出可见；用 `--resume`/`--only` 等选择器时还会带 `executed_steps` 列表）。若 `ecc.toml` 与 `project.json` 记录的基线值实际不一致（如 `pdk.root` 解析到了与首次运行记录不同的 PDK，或 `flow.preset` 与 workspace 声明的范围不一致），汇总块前会多一行 `warning: ...` 提示（`config_layer_diverged`），不影响执行结果。

**已有 workspace 的目标对齐（reconcile）**：再次 `ecc run` 时，`home/params.toml` 中显式保存的 start/end 范围继续作为目标，即使项目声明了 `flow.preset`，有界 fork 出的 workspace 也保持所选范围。否则使用项目预设或 workspace 已持久化的目标。显式 `--preset` 可覆盖保存的范围。CLI 将已持久化的账本与该目标对齐：

- 已持久化步骤是目标的**前缀**且未跑完 → 续跑，必要时**自动扩展**到目标终点（例如先用 `--preset synthesis_lec` 建的 workspace，`ecc.toml` 是 `rtl2gds` 且 `insert_steps = ["lec@synthesis"]`，再裸跑 `ecc run` 会从当前进度继续把物理流程跑完；没有该插入时目标缺少该 workspace 的 `lec@synthesis`，即 `flow_mismatch`）；
- 已持久化范围 ⊇ 目标且全部成功 → `no_op`（默认 resume 不会越过目标终点重跑更宽的账本）；
- 目标与持久化 flow **分叉**（既非前缀也非超集）→ `flow_mismatch`，按提示 `--overwrite` 重建或换新的 `--workspace`。

参数与选择器的边界：

- `--set KEY=VALUE` 只在**新建** workspace 时生效并记录到 `home/cli-param-overrides.json`；对已有 workspace 使用会报 `set_requires_fresh_run`（提示改用 `--overwrite` 或新 `--workspace`）；
- `ecc.toml` 的 `[params.*]` 对已有 workspace 同样不再生效（workspace 复用创建时的 `home/params.toml`），此时会附 `params_ignored_on_existing_run` 警告；
- `--preset` 只影响本次调用的目标，**不写回** `ecc.toml`：

```console
$ ecc run --preset bogus  # 非法 preset（不修改 ecc.toml）
[error]
  unsupported_preset
  preset: bogus
  presets: rtl2gds, syn_sta, synthesis_lec
  inspect: ecc config
rc=1
```

典型用法：

```bash
ecc run                                        # 创建 default；已有唯一活跃 workspace 时自动选择并续跑
ecc run --workspace baseline --preset rtl2gds  # 创建命名的完整流程 workspace
ecc run --workspace syn-only --preset syn_sta  # 只做综合的单步 workspace
ecc run --workspace cts-only --from cts --to cts      # 新建范围 workspace（别名写法 OK）
ecc run --workspace cts-route --from cts --to routing # 同上；两端都接受别名
```

新建范围 workspace 时只校验**入口步骤**所需的设计输入：Synthesis 要 `rtl`；post_route_lec 要 `netlist` + `golden_netlist`；pre_floorplan 要 `netlist`；macro_placement、post_floorplan、preplace、place、diff_sizing、CTS、legalization、Timing optimization、route、filler、RCX、drc、lvs 和 Harden 要 `def` + `netlist`；sta 还要 `spef`；`sdc` 声明了才校验。antenna_check 与 emir 需要 `def` 和 `netlist`，emir 还依赖上游电网和功耗数据。power_analysis 需要 `def`、`netlist` 和 `spef`。缺输入时按 `step_input_missing` 报错：

```console
$ ecc run --from cts --to routing          # 新建范围但缺 def/netlist
[error]
  step_input_missing step_input_missing: cts requires design.def
  step_input_missing step_input_missing: cts requires design.netlist
rc=1
```

例如，要复用已有 workspace `2` 的 post-floorplan 产物，新建一个只跑 placement 到 routing 的 workspace，先把**匹配的一对** DEF 和门级网表声明为新 workspace 的入口输入，再创建范围 flow：

```bash
PROJECT=~/projects/benchmark/gcd
STEP_DIR=$(python3 -c 'import json,sys; print(next(s["directory"] for s in json.load(sys.stdin)["steps"] if s["name"] == "post_floorplan"))' < "$PROJECT/2/home/flow.json")
SOURCE="$PROJECT/2/$STEP_DIR/output"

ecc project set design.def "$SOURCE/gcd_post_floorplan.def.gz" --project "$PROJECT"
ecc project set design.netlist "$SOURCE/gcd_post_floorplan.v.gz" --project "$PROJECT"
ecc run --project "$PROJECT" --workspace floorplan-2-place-route \
  --from placement --to routing
```

`ecc run` 不提供 `--def` 或 `--netlist` 选项；范围入口从 `ecc.toml` 的 `design.def` / `design.netlist` 读取。这个例子会在 `project.json` 中登记 `floorplan-2-place-route`，将两个文件复制到新 workspace 的 `origin/`，并从 placement 开始执行至 routing（不重跑 post_floorplan）。由于前两条命令会改动项目级 `ecc.toml`，它们也影响之后新建的 workspace；若原先未声明这些字段，可在创建完成后用 `ecc project unset design.def --project "$PROJECT"` 和 `ecc project unset design.netlist --project "$PROJECT"` 恢复项目默认入口。

### 5.2 workspace 模式（调试/复跑）

```bash
ecc run [--workspace NAME] [--resume [--to STEP] | --from STEP [--to STEP] | --only STEP [--force]]
```

- `--resume`：从第一个非成功的步骤继续（不给选择器时的默认行为）；
- `--from STEP`：已有 workspace 时从该步起重跑其后缀；与 `--to STEP` 配对可运行已有 flow 的包含式范围；
- 新 workspace 必须同时给出 `--from` 与 `--to`，动态构建这段包含式 flow；
- `--only STEP [--force]`：只跑一步，`--force` 用于该步已成功时强制重跑；
- `--resume`、`--only` 与范围选择互斥；新建范围不能与 `--preset`、`--resume`、`--only`、`--force`、`--overwrite` 组合；`--workspace` 可与 `--project` 组合；
- `--workspace` 可以是单段名称或绝对路径。绝对路径用于创建或登记项目外目标；登记后所有按 workspace 作用域的命令都可以使用清单中的 ID；
- **`--from`/`--only`/`--to`** 接受步骤名或其别名（见第 1 节）。拼错时报 `unknown_step` 并列出全部可用名：

```console
$ ecc run --workspace default --from synthsis   # 步骤名拼错
[error]
  unknown_step unknown step 'synthsis'; available steps: synthesis, lec@synthesis, pre_floorplan,
  macro_placement, post_floorplan, preplace, placement, diff_sizing, cts, legalization,
  timing_optimization, routing, filler, lvs, drc, antenna_check, post_route_lec, rcx, sta,
  power_analysis, emir, harden
  workspace: /tmp/gcd/default
```

- 原地修改 workspace：被重跑步骤的 `output/` 会被替换，下游步骤标记为 `Unstart`（输出文件保留，等后续运行）。某步的子目录从未创建过（如工具缺失导致 `Incomplete`）时，选择器会拒绝执行并报 `step_unavailable`。

```bash
ecc run --workspace default --resume               # 从第一个非成功步骤继续
ecc run --workspace default --from cts --to routing  # 重跑一个包含式范围
ecc run --workspace default --only placement           # 只跑一步（已成功则 no_op）
ecc run --workspace default --only placement --force   # 已成功也强制重跑这一步
ecc run --workspace default --from synthesis       # 从头重跑整个持久化后缀
```

误用选择器会得到明确报错（均 rc=1）：

```console
$ ecc run --resume            # 项目里还没有任何 workspace
[error]
  selector_requires_workspace

$ ecc run --to routing          # --to 不能脱离 --from 单独出现
[error]
  flow_range_requires_pair

$ ecc run --from cts          # 新建目标上 --from 必须与 --to 配对
[error]
  flow_range_requires_pair

$ ecc run --force             # --force 只属于 --only
[error]
  force_requires_only

$ ecc run --from cts --to routing --preset rtl2gds   # 新建范围与其他选择器互斥
[error]
  selector_conflict

$ ecc run --workspace a/b     # 相对路径非法；应使用单段名称或完整绝对路径
[error]
  invalid_workspace invalid_workspace: 'a/b' is not a single workspace name
```

### 5.3 run 错误码速查

| 错误码 | 触发场景 | 处理 |
|---|---|---|
| `run_exists` | 目标目录已存在但不是有效 ECC workspace（无 `home/flow.json`） | `--overwrite`（有安全校验）或换 `--workspace` |
| `overwrite_refused` | `--overwrite` 的目标不是真正的 ECC workspace 目录 | 人工确认目录内容后手动清理 |
| `invalid_workspace` | workspace 名含 `/`、是相对路径、是 `.`/`..`，或长度超过 200 字节；或目录不是可加载的 workspace | 使用简单名称（如 myproject）或完整绝对路径 / 检查目录（如 /home/user/myproject） |
| `workspace_required` | 项目有多个活跃 workspace 但没传 `--workspace` | 按报错列出的名称指定其一 |
| `workspace_not_declared` | `--workspace` 名与 `project.json` 声明的 id 不一致（含别名指向已声明路径） | 使用报错中给出的已声明 id |
| `workspace_path_not_absolute` | 导入路径不是绝对路径 | 为 `workspace import` 传入绝对 workspace 目录 |
| `workspace_path_unsafe` | 路径是项目根目录、legacy `runs/` 目录、包含项目目录，或父目录不存在 | 选择安全目录，并确保父目录已存在 |
| `workspace_path_whitespace` | 新 workspace 的路径包含空白字符，而其 flow 含 Sizer 步骤（`preplace`、`timing_optimization`），Sizer 读不了这样的路径 | 使用不含空格的项目目录和 workspace 名称，或给 workspace 指定一个不含空格的绝对路径 |
| `workspace_id_conflict` | workspace ID 已登记在另一个路径 | 使用已登记的 ID/路径，或更换目录 basename |
| `workspace_path_conflict` | 规范化后的路径已登记给另一个 workspace ID | 使用已登记 ID 或更换目录 |
| `workspace_not_importable` | 目录不是受支持的 ECC workspace，或其 design/PDK 身份与项目不匹配 | 指向该项目的有效 workspace |
| `workspace_conflict` | 同名 workspace 已声明在另一个路径 | 换名称 |
| `workspace_registration_failed` | 向 `project.json` 登记新 workspace 失败（清单不可写等） | 检查 `project.json` 可读写后重试 |
| `legacy_workspace_unsupported` | 在 legacy `runs/` 项目上执行 `ecc run` | 新建项目与 workspace |
| `selector_requires_workspace` | 全新项目上直接用 `--resume`/`--only` | 先跑一次 `ecc run` |
| `selector_conflict` | `--resume`/`--from`/`--only` 组合使用，或新建范围搭配 `--preset` 等 | 只保留一个选择器 |
| `flow_range_requires_pair` | `--to` 单独出现；或新建目标上 `--from` 无 `--to` | 补齐配对参数 |
| `force_requires_only` | `--force` 未搭配 `--only` | 加 `--only STEP` |
| `unsupported_preset` | `--preset` 不在受支持列表 | 从报错中的 `presets:` 选择 |
| `step_input_missing` | 新建目标的入口步骤缺 `rtl`/`netlist`/`def`/`spef` 等输入 | 在 `ecc.toml` 补齐对应 `[design]` 字段 |
| `unknown_step` | 选择器步骤名不在持久化 flow 里 | 照抄报错列出的可用步骤名 |
| `step_unavailable` | 选择的步骤在 workspace 中没有可用子目录（此前创建失败） | 先修复环境（`ecc doctor`）后 `--overwrite` 重建 |
| `flow_mismatch` | 目标 flow 与 workspace 持久化 flow 分叉 | `--overwrite` 重建，或新 `--workspace` |
| `set_requires_fresh_run` | 对已有 workspace 用 `--set` | `--overwrite` 或新 `--workspace` |
| `env_not_ready` | 新建/`--overwrite` 目标预检发现必需工具缺失 | 按 `ecc doctor` 输出补齐 |
| `step_input_missing` 之外的 `config_error` | `ecc.toml`/清单参数校验失败 | `ecc check` 查看具体字段 |

### 5.4 步骤失败时，以及运行事件流

步骤没有完成时，ECC 把原因记在该步骤的账本记录里（`home/flow.json` 和步骤目录下的 `state.json`）。`ecc run`、`ecc status`、`ecc diagnose run` 都从这里读取并报告：

| 字段 | 含义 |
|---|---|
| `failed_step` | 第一个没有完成的步骤（仅 `ecc run`） |
| `failure_kind` | `tool_error`：工具报告失败；`tool_crash`：工具被信号杀死（SIGSEGV、SIGABRT 等）；`outputs_missing`：工具结束了但没有写出步骤产物；`cancelled`：步骤运行中整个运行被取消；`interrupted`：步骤结束前 ECC 进程已停止（在回收该运行时记录，§6.5）；`engine_error`：ECC 自身无法运行或记录该步骤；`input_error`：设计输入或设置写错；`missing_tool`：步骤所需工具没有安装（这两种只在识别出原因时出现，见下文）；`gate_blocked`：前面某一步的检查单处于阻塞状态，该步骤没有运行（状态保持不变） |
| `reason` | 一句话原因：步骤日志结尾处那组错误的第一条；没有时是 ECC 观察到的情况。不能确定那条错误就是原因时，写成 `Possible reason: …` |
| `reason_log` | `reason` 所在位置，相对 workspace：`<步骤日志>:<行号>`；日志里没有哪一行是原因时只有 `<步骤日志>` |
| `failure_code`、`hint` | ECC 识别出原因时：原因的固定错误码，以及怎么处理（见下表） |
| `log_cmd` | 查看该步骤日志的命令 |
| `resume_cmd` | 从失败步骤起重新运行的命令（仅 `ecc run`） |

```console
$ ecc run --plain        # ecc.toml 里 design.top 写错
workspace_id=default status=failed ... failed_step=synthesis failure_kind=tool_error reason="ERROR: Module `gcd_wrong' not found!" reason_log=01_synthesis_yosys/log/synthesis.log:78 log_cmd="ecc log synthesis --workspace default" resume_cmd="ecc run --workspace default --resume"
```

TEXT 输出以 `failed step:`、`reason:`、`at:` 行显示同样的内容。在终端里，进度显示也会在失败步骤下方直接给出原因，以及带行号的证据行：

```console
> synthesis (yosys)
✗ synthesis (yosys) incomplete 0:00:02
  log: 01_synthesis_yosys/log/synthesis.log
  inspect: ecc log synthesis --workspace default
  reason: ERROR: Module `gcd_wrong' not found! (tool_error)
    78 ERROR ERROR: Module `gcd_wrong' not found!
    79 ERROR ERROR: TCL interpreter returned an error: Yosys command produced an error
```

`ecc run -v` 另外为步骤内每个结束的子阶段显示一行 `· <子阶段> <状态> <耗时>`，并在失败步骤下方显示最后一个错误附近最多 50 行步骤日志（完整日志用 `ecc log STEP`）。`--json`（`run` 与 `status`）另外附带完整的 `failure` 记录：

```json
"failure": {
  "kind": "tool_error",
  "summary": "ERROR: Module `gcd_wrong' not found!",
  "message": "synthesis(yosys) worker reported failure: step synthesis reported failure",
  "log": "01_synthesis_yosys/log/synthesis.log",
  "evidence": [
    {"line": 78, "level": "error", "text": "ERROR: Module `gcd_wrong' not found!"},
    {"line": 79, "level": "error", "text": "ERROR: TCL interpreter returned an error: Yosys command produced an error"}
  ]
}
```

只有步骤日志结尾处的错误才用来解释失败：工具也会打印它能恢复的错误，重复十次及以上的消息不算。`summary` 取这组错误的第一条，`evidence` 保留第一条和最后两条互不相同的错误（`level` 为 `error` 或 `crash`）。步骤被强制杀死、没有写出产物或 ECC 自身出错时，`summary` 先说明这一点，再把该错误写成可能的原因。上一次尝试留下的日志行不使用。崩溃时还保留崩溃之前最可能解释它的两条警告，例如 Sizer SIGSEGV 之前的 `[WARNING STA-0366] port 'clock_x' not found.`。日志不以错误结尾时，改为给出最后三行，前面列出工具继续运行下去的那些错误（`level` 为 `context` 或 `warning`）。每行最长 300 个字符。错误行与警告行按各集成工具实际打印的格式识别（先去掉终端颜色码）：Yosys 的 `ERROR:`/`Warning:`、OpenSTA 风格的 `[ERROR XXX-nnnn]`/`[WARNING XXX-nnnn]`、ECC-Tools 的 `Error`/`Warn` 标记、Python logging 与 traceback、`file:line: error`、崩溃信号；只是含有 "error" 字样的行（`"error": null`、`0 errors`）不算。`ecc log STEP` 高亮的也是这些行（§7）。

识别出的原因。对下面这些情况，记录里还有 `code` 和 `hint`（运行与 status 记录里是 `failure_code`/`hint`，TEXT 输出里是一行 `hint:`），失败类型也换成原因的类型。只是可能的原因不改变失败类型，`hint` 以 `Likely cause, not certain:` 开头。

| `code` | 类型 | 识别依据 | 提示内容 |
|---|---|---|---|
| `synthesis.top_not_found` | `input_error` | Yosys ``ERROR: Module `X' not found!`` | RTL 里最接近的模块名，或 RTL 定义了哪些模块 |
| `synthesis.module_not_found` | `input_error` | Yosys ``ERROR: Module `X' referenced in module `Y' in cell `Z' is not part of the design.`` | 哪个模块的哪个单元引用了它；RTL 里名字最接近的模块；把定义它的文件加进 `design.rtl`，或改正名字 |
| `synthesis.rtl_error` | `input_error` | Yosys `<文件>:<行>: ERROR: …` | Yosys 报告的文件和行（语法错误时可能是出错位置的下一行） |
| `timing.port_not_found` | `input_error` | 综合阶段的时钟检查 `ERROR: clock target 'X' of the timing constraints is not a port …`，或 `[ERROR STA-nnnn] port 'X' not found.`；如果只是 `[WARNING STA-nnnn] …`，且工具随后崩溃、没有其他错误，则是可能的原因 | 检查时序文件（`design.sdc`）里写的端口名 |
| `step.input_missing` | `input_error` | `… cannot run: missing …` | 在 `[design]` 里声明该输入，或让运行范围从能产出它的步骤开始 |
| `tool.not_found` | `missing_tool` | `… executable not found …` | `ecc doctor` |
| `resource.out_of_memory` | `tool_crash` | 内存不足的报错（`std::bad_alloc`、`MemoryError`、`Cannot allocate memory`、`out of memory`） | 腾出内存，或调小 `[flow] max_parallel_steps` |
| `step.killed` | `tool_crash` | 步骤进程被 SIGKILL 杀死（退出码 -9），且没有内存不足的报错说明原因。代码只说 ECC 观察到的事实：没有信息能说明是谁发的信号 | 多半是系统的内存不足保护（那就腾出内存，或调小 `[flow] max_parallel_steps`）；也可能是人或别的程序杀的（`kill -9`、作业时限、容器内存上限），那就重跑该步骤 |
| `checklist.prerequisite_blocked` | `gate_blocked` | 检查单门禁拦下了该步骤 | 前面那一步被阻塞的检查项；`ecc report checklist` 查看原因 |

在项目里修正的设计输入（`ecc project set …`、改过的 RTL 或时序文件）不会自动进入已有的 workspace：它一直使用创建时复制的输入，直到 `ecc workspace refresh NAME` 按 `ecc.toml` 重建它（§8.5），之后再运行即可。新建的 workspace 会直接使用修正后的输入。

下一步怎么做取决于失败类型。`cancelled` 或 `interrupted` 之后，`ecc run --workspace NAME --resume` 会原样重跑该步骤，`ecc diagnose run` 的 `next_actions` 给出的就是这条命令。`missing_tool` 时 `next_actions` 是 `ecc doctor`。其他类型原样重跑只会再失败一次：先看原因和提示（以及 `ecc log STEP`，此时 `next_actions` 只有这一条），修正问题后，再执行失败运行输出里的 `resume_cmd`（设计输入的问题先执行 `ecc workspace refresh`）。

**工具忽略了的设置。** 步骤可能成功了，但它的工具自行改掉了某个设置。ECC 从步骤日志里识别这类决定，记在该步骤的账本记录里（`notices`，每项为 `{"code", "message", "level", "param", "values"}`）。提醒分两级：设置是有人选的（项目、workspace 或本次运行）却没生效，是 `warning`；设置本来就是默认值，是 `info`，不需要做什么。`ecc run` 把本次运行过的步骤的 `warning` 提醒报告为警告记录：`kind=warning warning=<code> steps=<steps> reason=<说明>`（TEXT 为 `warning: <steps>: <说明>`），提醒内容相同的步骤合成一条。`ecc status` 在每个步骤上给出 `notices`（`warning` 提醒的代码列表；`--json` 另有 `notice_details`，其中也包含 `info` 提醒）。目前能识别的一种：

```console
$ ecc run --from synthesis --to timing_optimization --set placement:place.target_density=0.3 --plain
...
kind=warning warning=place.target_density_ignored steps="[\"placement\"]" reason="place.target_density 0.3 is below the design utilization 0.571, so DreamPlace placed at 0.571 instead; set place.target_density to at least 0.571 to choose the density."
```

placement 之后还会再布局的步骤（`diff_sizing`、`legalization`、`timing_optimization`）用的是默认密度，设计更密时 DreamPlace 同样会改掉它：这些提醒是 `info`，运行不为它们打印警告。`place.target_density` 保持默认值时，运行完全不打印这条警告；事件流里仍有 `info` 级的 `step.notice` 事件。

**运行事件流。** 带 run id 登记的运行（有 `project.json` 的项目里每次 `ecc run` 都是；`--run-id` 指定 id，否则由 ECC 生成）会边运行边把事件追加到 workspace 的 `log/<run_id>.events.jsonl`，每行一个 JSON 对象。运行结果记录在 `run_id` 和 `events` 字段里给出该文件。每个事件都有 `schema_version`、`seq`、`time`、`run_id`、`event`、`level`（`info` / `warning` / `error`）和 `message`（给人看的一行文字）；步骤事件另有 `step`/`tool`，有数据时另有 `data`：

| `event` | `data` |
|---|---|
| `run.started` | `intent`、`steps`、`ecc_version`、`pid` |
| `step.started` | `log`：步骤日志，相对 workspace |
| `stage.updated` | 步骤内开始或结束的子阶段：`name`、`state`、`runtime`、`peak memory (mb)` |
| `step.skipped` | `status` |
| `step.finished` | `status`、`runtime`、`peak_memory_mb`、`checklist_status`；未完成的步骤另有 `failure`（即上面的记录）；advisory 步骤未通过时 `level` 为 `warning` |
| `step.progress` | 步骤运行期间每 30 秒一条：`elapsed_s`、`line`（步骤日志最后一行）；DreamPlace 布局另有 `iteration`、`hpwl`、`overflow` |
| `step.metrics` | 步骤成功后：`metrics`，每项为 `{"id", "value", "unit"}`（来自该步骤的 `analysis/qor_metrics.json`）；消息里列出该步骤自己测得的指标 |
| `step.parameters` | 步骤用到了非默认参数时：`parameters`，每项为 `{"param", "value", "default", "source"}`（来自该步骤的 `params.json`） |
| `step.notice` | 步骤的工具自行做出的决定（`level` 为 `warning`；设置是默认值时为 `info`）：`code`、`param`、`values`。`place.target_density_ignored`：`place.target_density` 低于设计利用率，DreamPlace 忽略了它，按利用率布局 |
| `run.finished` | `status`（`succeeded` / `failed` / `cancelled` / `interrupted`）、`executed_steps`、`failed_steps`；运行因引擎自身的错误停止时另有 `error`（引擎的原始错误文本）。`message` 写出第一个失败步骤及其失败记录里的类别和原因 |

```console
$ jq -c '{event, level, message}' default/log/<run_id>.events.jsonl | tail -3
{"event":"step.started","level":"info","message":"synthesis (yosys) started"}
{"event":"step.finished","level":"error","message":"synthesis (yosys) failed (input_error): ERROR: Module `gcd_wrong' not found!"}
{"event":"run.finished","level":"error","message":"run failed at synthesis (input_error): ERROR: Module `gcd_wrong' not found!"}
```

运行过程中可以跟读该文件（`tail -f`）。写事件流永远不会让运行失败：写不了时运行照常继续，只记一条警告。

## 6. status — 查看 run 与步骤状态

```bash
ecc workspace list [--project DIR] [--plain|--json]
ecc status [--project DIR] [--workspace NAME] [--plain|--json]
```

`ecc workspace list` 根据运行进程登记和流程账本推导每行的 `status`，不直接采用 `project.json` 的旧字段 `workspaces[].status`。已归档的工作区优先显示 `archived`；其余工作区优先显示 `running` 或 `orphaned`，否则显示 `flow_state`（`not_started`、`in_progress`、`ongoing`、`success`、`failed`、`missing` 或 `corrupt`）。`--json` 和 `--plain` 始终给出 `flow_state` 和 `run_state`，包括归档行。`active` 仅表示未归档，不表示正在运行。单个工作区缺失或损坏只影响该行。

`status` 是轻量进度速查；完整的分步证据报告用 `ecc report step`（§12.4）。
`--workspace` 是已存在的受管 workspace 名称，可与 `--project` 组合。`--json`
以 JSON 记录数组输出各步骤记录。未完成的步骤带有 `failure_kind`、`reason`、
`reason_log`（TEXT 在该步骤下显示 `reason:` 与 `at:`）；`--json` 另附完整的
`failure` 记录（§5.4）。

```console
$ ecc status
[status]
  workspace id: default
  status: failed
  workspace: /tmp/gcd/default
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
    placement (dreamplace) incomplete
      log: ecc log placement --workspace default
    cts (ecc) unstart
      log: ecc log cts --workspace default
    ...

$ ecc status --plain
workspace_id=default status=failed workspace=/tmp/gcd/default flow_state=failed run_state=idle inspect_cmd="ecc status --workspace default" log_cmd="ecc log --workspace default"
step=synthesis tool=yosys status=success runtime=0:0:17 log_cmd="ecc log synthesis --workspace default"
step=lec@synthesis tool=kepler_formal status=success runtime=0:0:1 log_cmd="ecc log lec@synthesis --workspace default"
...
```

`ecc status` 的首条记录分别给出 `run_state` 和 `flow_state`。即使工作区已归档（`archived=true`），也会报告执行情况：

- `running`：本机进程存活，或登记在远端（`running_remote`，本机无法确认存活）。启动后尚未产生 `flow.json` 时返回 0，`flow_state=missing`。
- `orphaned`：本机登记进程已失效、受管工作区存在未登记且可恢复的 `Ongoing` 步骤，或登记信息损坏（`invalid_runtime`）。请查看 `runtime_issue`，仅在给出 `reconcile_cmd` 时按提示恢复。查询本身不会修复状态。
- `idle` 时，`status` 保留账本聚合值 `success / partial / failed / ongoing / unstart`（`partial` 表示成功与未开始步骤并存），账本缺失或损坏时为 `missing / corrupt`。账本可读时返回 0 并列出步骤明细，即使存在孤儿运行；不可用时除上述启动场景外返回 1。

步骤级状态为 `success / incomplete / unstart / ongoing / pending / invalid`。新 workspace 还可能在 step 记录中包含 `checklist_status`、`checklist_blocked` 和 `checklist_failed_items`；旧 workspace 没有这些字段时保持原输出。综合级 LEC 未证明时步骤失败并终止流程。

## 6.5. process — 查看、取消或恢复运行进程

以自动化选项（`--run-id`、`--no-wait`、`--log-file`；见 §5.1）启动的 run 会把自身登记
到项目 manifest，detached 或崩溃的 run 因此始终可观测：

```bash
ecc process inspect [--run-id ID] [--project DIR] [--workspace NAME] [--plain]
ecc process cancel --run-id ID [--force] [--project DIR] [--workspace NAME] [--plain]
ecc process reconcile [--run-id ID] [--no-wait] [--project DIR] [--workspace NAME] [--plain]
```

- `inspect` 报告所选 workspace（或某个 `--run-id`）的存活运行进程条目：run id、runtime id、
  pid 和日志路径；登记的身份已失效且没有存活进程持有 workspace 锁时报 `process_not_found`。
- `cancel` 请求取消登记的 run：默认发送经 pid 校验的取消信号；此后不再启动任何步骤，仍在运行的步骤
  （并行阶段中所有正在运行的步骤）会停止其工具进程并记为 `incomplete`，随后 run 结束；
  `--force` 向 run 的整个进程组发送 SIGTERM（run 必须仍拥有独立进程组，否则报
  `process_identity_changed`）。
- `reconcile` 在 run 崩溃或被杀后修复持久化 flow：把没有终态的步骤恢复到一致状态并清除
  过期的登记条目；记录列出 `recovered_steps`。当 `workspace_busy` 或进程过期报错已不符合
  现实时使用它。

三个子命令都接受标准 `--project`/`--workspace` 选择器；reconcile 的 `--no-wait` 在 manifest
锁被占时不等待（直接报 `workspace_busy`）。

```console
$ ecc process inspect --workspace trial     # 没有登记的运行进程时
[error]
  process_not_found No runtime process is registered
rc=22
```

## 6.6. 实验记录与隔离复现

`ecc receipt --workspace DIR` 仅读取已保存的证据，不执行步骤，默认向终端输出 Markdown。可用 `--format json` 或 `--output FILE`。
`ecc repro ATTEMPT_ID --workspace DIR --dry-run` 查看已隔离尝试的复现清单，可用 `--invocation ID` 选择具体调用。去掉 `--dry-run` 即在独立沙箱中执行，支持 `--out DIR` 和 `--json`。两条命令都使用工作区目录。

## 7. log — 查看日志

```bash
ecc log [STEP] [--project DIR] [--workspace NAME] [--plain|--json]
ecc log STEP --errors [--limit N]
ecc log [STEP] --events [--run-id ID] [--type TYPES] [--level LEVEL] [--limit N]
```

不带 STEP 列出全部日志文件（run 级 flow 日志 + 各步骤日志，含尾部预览）；带 STEP 打印该步骤日志内容（TEXT 模式高亮错误行与警告行，识别方式见 §5.4）。

`ecc log STEP --errors` 只保留该步骤日志里的错误、崩溃和警告行，每行带行号，默认只给最后 50 行（`--limit N` 改数量）；没有这类行时报 `log_status: no_errors`。步骤失败时，输出的第一条是 ECC 记录的失败原因（`failure_kind`、`reason`、`reason_log`，识别出原因时还有 `failure_code`/`hint`，同 `ecc status`；TEXT 为 `reason:`、`at:`、`hint:`）：原因不一定是日志里的某一行，比如工具抛出了异常而没有打印错误。识别规则同 §5.4，适合快速查看，也适合不该通读几千行日志的 Agent。不加 `--errors` 的 `ecc log STEP` 仍显示完整日志。

`ecc log --events` 显示 workspace 最近一次运行（或 `--run-id ID` 指定的运行）的事件流（§5.4）。带 STEP 时只保留该步骤的事件；`--type` 保留指定的事件类型（逗号分隔，如 `step.finished,step.notice`），`--level` 保留不低于 `info`、`warning` 或 `error` 的事件，`--limit N` 保留最后 N 条。`--json` 按原样给出每个事件（含 `data`）；`--plain` 和 TEXT 给出其平铺字段。没有事件流的 workspace 报 `log_status: no_events`，未知的 `--run-id` 报错误 `run_not_found`。

```console
$ ecc log synthesis --errors
[log] step=synthesis errors and warnings
  source: 01_synthesis_yosys/log/synthesis.log
  78 error ERROR: Module `gdc' not found!
  79 error ERROR: TCL interpreter returned an error: Yosys command produced an error
  inspect: ecc log synthesis --workspace default

$ ecc log --events --level warning
[events] log/f942f8be-4226-47c0-a45d-c641affd122f.events.jsonl
  11:18:55 warning step.notice      placement (dreamplace): place.target_density 0.4 is below the design utilization 0.511, so DreamPlace placed at 0.511 instead; ...
```

运行日志（`log/<design>.<时间>`）每件事一行，格式为 `<时间> <级别> <内容>`：载入 workspace 时记录 workspace 与参数；之后每个单独运行的步骤依次有 `== <tool> - begin step - <step> ==`、`[STEP] … worker started`、`[RESULT] … state=… runtime=… mem=…` 和 `== … end step … ==`（并行运行的步骤只有 `[STEP]`/`[RESULT]` 两行）；运行结束时记录一张各步骤状态表。`DEBUG` 行是排查用的说明，表示的是正常情况，例如某一步没有指标。警告和错误同时以 `WARNING: <内容>` 写到 stderr。一次运行的结构化记录是它的事件流（§5.4）。STEP 接受步骤名（`synthesis`）或别名（`synth`）；步骤尚未运行（日志不存在）时报 `log status: missing`，名字拼错报 `unknown_step`。

```console
$ ecc log
[logs]
  run  log/gcd.2026-09-03_17-34-35
    tail:
      flow : /path/gcd/default/home/flow.json
      name | tool | state | runtime
      Synthesis | yosys | Success | 0:0:15
  inspect: ecc log --workspace default
  synthesis  01_synthesis_yosys/log/synthesis.log
    tail:
      synthesizing gcd...
  inspect: ecc log synthesis --workspace default

$ ecc log synthesis
[log] step=synthesis
  source: 01_synthesis_yosys/log/synthesis.log
        synthesizing gcd...
  inspect: ecc log synthesis --workspace default

$ ecc log nosuchstep
[error]
  error
  step: nosuchstep
  status: unknown_step
  inspect: ecc status --workspace default
rc=1
```

## 8. config — 查看解析后的配置

```bash
ecc config [STEP] [--project DIR] [--workspace NAME] [--plain|--json]
```

`--workspace` 将步骤视图限定到指定的受管 workspace；项目级视图仍以项目为作用域，读取项目目录
的 `ecc.toml`。LEC 步骤、`lvs`、`post_route_lec`、`power_analysis`、`harden` 没有步骤级配置
（Tcl 驱动、工具默认，或复用 `db_ecc.json`）。

不带 STEP 输出项目级配置（`ecc.toml` 键 + 解析后的绝对路径）；带 STEP 列出该步骤在 workspace `config/` 下实际生效的配置文件。

```console
$ ecc config --plain    # 项目级（节选）
config=design.name scope=project value=gcd resolved=gcd source=ecc.toml
config=design.top scope=project value=gcd resolved=gcd source=ecc.toml
config=pdk.name scope=project value=ics55 resolved=ics55 source=ecc.toml
...

$ ecc config pre_floorplan  # 步骤级
[config]
  step:
    db_ecc.json (config)
      path: default/config/db_ecc.json
  inspect: ecc config pre_floorplan
    floorplan_ecc.json (config)
      path: default/config/floorplan_ecc.json
  inspect: ecc config pre_floorplan
```

## 8.5. project / workspace — 编辑项目资源与刷新 workspace

`ecc project` 在 manifest 项目中会同步更新项目根目录的 `ecc.toml` 与 `project.json` 的 `base_design`；它不修改已创建 workspace 的快照。非 manifest（legacy/virgin）项目只写 `ecc.toml`。支持的字段覆盖 `[design]` 的 `name`、`top`、`rtl`、`netlist`、`golden_netlist`、`def`、`sdc`、`spef`、`clock_port`、`frequency_mhz`，以及 `pdk.name`、`pdk.root` 和 `flow.preset`。

```bash
ecc project set design.def inputs/gcd.def
ecc project set design.rtl rtl/gcd.sv rtl/alu.sv  # 整体替换 RTL 列表
ecc project add design.rtl rtl/fifo.sv
ecc project remove design.rtl rtl/alu.sv
ecc project unset design.spef
ecc project show [KEY]
ecc project apply [--set KEY=VALUE...] [--unset KEY...] [--add-rtl FILE...] [--remove-rtl FILE...]
                                      # 一次 manifest 修订内原子应用多项修改
ecc project baseline <WORKSPACE_ID> [--reason TEXT]   # 选定以哪个 workspace 的已存 QoR 作为项目基线
ecc project reconcile                 # 修复可证明的项目中间状态（如未完成的删除）
ecc project doctor [--fix]            # 交叉核对 project.json 与 workspace 目录；--fix 显式修复
```

当 `design.sdc` 指向五组时序输入文件时，第一条 `primary_clocks` 命令提供时钟对象和频率。
`project set` 和 `project apply` 仍会写入 `[design]` 的 `clock_port` / `frequency_mhz`，
同时输出 `warning=timing_inputs_override_design`，说明这些声明不能覆盖时序文件。
修改时钟请编辑该文件中的 `create_clock` 命令，再创建新的 workspace。
旧工作区快照可能用 `sdc.clock_list` 保存时钟。新的时序输入文件使用 `primary_clocks`。
同时用这两个字段定义时钟会报错。

`project set`/`unset`/`add`/`remove` 对 manifest 项目也走同一条原子更新路径，立即同步
`project.json.base_design`；`project apply` 可把多项修改打包成一次原子 manifest 更新
（失败时不会出现改了一半的组合）。`project baseline` 记录后续 run 以哪个已声明
workspace 的已存 QoR 为对比基线。`project doctor`（不要与环境自检 `ecc doctor`
混淆，见 §4）报告缺失的目录、无法读取的 workspace，以及未登记的 workspace 目录。
运行状态、流程范围和参数以 workspace 文件为准，不再比较或重写 manifest 的缓存字段。
存在问题时退出码为 1；`--fix` 移除缺失目录的登记项、登记未注册的目录；无法读取的
workspace 需要手动恢复文件，并保留其登记项。

### 将 RTL 导入项目

`ecc rtl import` 会把设计输入复制到项目自己的 `rtl/` 目录，
并同步更新 `ecc.toml` 与 `project.json`。建议在用 ECOS Studio 打开项目前
先完成这一步，这样后续创建 Workspace 时不再依赖原始源码目录：

```bash
ecc rtl import \
  --filelist /designs/gcd/sources/sources.f \
  --project /projects/gcd

ecc rtl import \
  --verilog /designs/gcd/top/gcd.v \
  --verilog /designs/gcd/common/defs.vh \
  --project /projects/gcd
```

对于 filelist，路径以 filelist 所在目录为基准解析。filelist 本身和它引用
的文件都会复制到 `<project>/rtl/` 下，并保留原有的相对目录结构。复制后的
filelist 会被重写为只引用项目内路径。每个 `+incdir+` 目录连同其下的全部文件
一起导入：位于 filelist 所在目录之内的保持相对路径，其余的（`../common`、
绝对路径）按目录名放到 `rtl/` 下，并改写对应的指令；目录不存在时以
`rtl_incdir_not_found` 拒绝。目标文件默认不能覆盖，确认要覆盖时
才使用 `--force`。不支持的递归/库文件选项（`-f`、`-v`、`-y`）需要在导入
前手动展开。

通过了 ECC-FE 前端流程的设计，从它的交接清单导入，即 `ecc-fe handoff`
写出的 `handoff.json`（也可以给出它所在的目录）：

```bash
ecc rtl import \
  --from-fe /designs/core/handoff/default \
  --project /projects/core
```

导入时只读取这份清单，不读取 ECC-FE 工程的其他内容。清单列出的源文件和
头文件按原有目录结构复制到 `<project>/rtl/` 下，并生成 `rtl/design.f`，
其中带有设计的 include 目录、宏定义（`+define+`）和参数覆盖
（`-G NAME=value`）。`design.top` 取自清单。清单提供的时钟端口和频率
也会写入 `[design]`。以下情况会拒绝导入：

| 错误 | 含义 |
| --- | --- |
| `fe_handoff_not_found`、`fe_handoff_invalid` | 路径下没有清单，或它不是 `ecc-fe` 写出的清单。 |
| `fe_handoff_unsupported_version` | 清单的 schema 版本不被当前 ECC 支持。 |
| `fe_handoff_incomplete` | 前端流程没有完成（`ecc-fe handoff --allow-incomplete`）。 |
| `fe_handoff_file_missing`、`fe_handoff_file_changed` | 清单列出的文件已不存在，或内容与前端检查时不同；请重新执行 `ecc-fe handoff`。 |
| `fe_handoff_unsupported` | 设计使用了库目录（`-y`）。 |

清单给出的时序约束（`ecc-fe handoff --sdc`，或前端工程的 `design.sdc`）
是 ECC 时序输入文件时会一并导入，即 `timing_constraints_template.tcl` 那样的
五个 TOML 字符串：文件复制到 `<project>/constraints/`，并写入 `design.sdc`。
ECC 不读取完整的 SDC/Tcl 脚本，因此不会转换这类文件：设计照常导入，项目的
`design.sdc` 保持不变，并给出 `fe_handoff_sdc_not_imported` 警告；请把其中的
命令填入项目时序输入的五个字段。

导入会把清单里的时钟端口和频率写入 `[design]`，并在结果里给出项目实际采用的
频率（`frequency_mhz`）。如果项目的 `design.sdc` 时序输入声明了主时钟，端口和
频率都以它为准：

- 导入会更新 `ecc init` 的默认模板，以及上次交接导入生成且未被修改的模板，
  将时钟端口和周期（`1000 / frequency_mhz`）写入 `primary_clocks`。
- 改动过的时序输入会保留。它的时钟端口或频率与设计不一致时，导入给出
  `clock_port_mismatch` 或 `fe_handoff_frequency_mismatch` 警告；请修改时序输入里
  的 `primary_clocks`。
- 时序输入是随交接清单一起导入的，则不比较频率。

交接清单明确说明设计无时钟且未附带时序输入时，ECC 可以解除对默认模板的引用，
清除原有时钟端口，并启用 `flow.no_clock`。之后导入带时钟的设计时，如果
无时钟设置是导入命令自动写入的，ECC 会清除它。用户明确设置的值以及旧版 ECC
中来源无法确认的设置会保留。创建新的 Workspace 前，请检查
`fe_handoff_clock_mode_mismatch` 和其他时序警告。

该命令会写入 `ecc.toml` 的 `design.rtl`，并更新
`project.json.base_design.rtl_list` 及源输入元数据。创建 Workspace 前建议先
检查项目：

```bash
ecc check --project /projects/gcd
ecc workspace create default --project /projects/gcd
```

如果项目中已经存在 Workspace，导入新的 RTL 不会直接修改已有 Workspace。
需要显式使用更新后的项目配置重建：

```bash
ecc workspace refresh default --project /projects/gcd
```

随后可以在 ECOS Studio 中打开 `/projects/gcd/project.json`；Workspace 创建流程
会使用项目内的 RTL 声明。导入后不要直接删除或移动 `rtl/` 目录，除非同步更新
`ecc.toml`。

`ecc workspace import WORKSPACE --path DIR --project PROJECT` 把已有 ECC workspace 登记到 `project.json`，不执行 flow、不修改 workspace 内文件，也不移动目录。`WORKSPACE` 是后续命令使用的逻辑 ID；`--path` 必填且必须是完整绝对目录。导入会只读检查持久化 flow、状态、design、PDK 和参数，然后原子地登记路径：

```bash
ecc workspace import archive \
  --project /projects/gcd \
  --path /data/ecc-runs/gcd/archive

# 导入后按 ID 选择 workspace。
ecc status --project /projects/gcd --workspace archive
ecc run --project /projects/gcd --workspace archive --resume
```

导入会拒绝格式错误或不兼容的 workspace、重复 ID/路径、受保护路径，以及不再支持的 legacy 项目。如果只有 `ecc.toml` 而还没有 `project.json`，成功导入时会先创建 schema-v1 manifest，再登记该 workspace。

`ecc workspace refresh NAME --project DIR` 用当前 `ecc.toml` 重建一个已在 `project.json` 声明的 workspace，但不执行 flow。它会在清单已声明的路径上替换该 workspace 的复制输入、工具配置、状态和产物；完成后再执行 `ecc run --workspace NAME`。替换前会把受管 JSON 配置和 `macro_location.tcl` 与 `home/config-derived-manifest.json` 比对；如其中任一文件在上次派生后被改过，则返回 `derived_configs_modified`、列出文件，并保持 workspace 不变。应先审查修改，尽量通过 `ecc param`/`ecc macro`/`ecc.toml` 表达；确定丢弃时才传 `--force`。旧 workspace 若还没有派生清单，因无比对基线，首次 refresh 会直接进行。`ecc run --workspace NAME --overwrite` 仍是显式重建并立即执行的快捷方式：

```console
$ ecc workspace refresh default
[status]
  workspace id: default
  status: refreshed
  workspace: /tmp/gcd/default
  run: ecc run --workspace default

$ ecc workspace refresh nosuch
[error]
  workspace_not_declared workspace_not_declared: unknown workspace 'nosuch'; declared workspaces: default
rc=1

$ ecc workspace refresh default --force   # 明确要丢弃检测到的配置修改
$ ecc workspace refresh default --keep-backup   # 被替换的目录保留为归档的 .replace-backup-* 同级目录
```

入口输入、PDK 路径和 `flow.preset` 的改动必须走 refresh，因为它们会改变 workspace 的输入快照或 flow 结构。只调已有 workspace 的参数还可以用 `ecc param edit --workspace NAME` 或 `ecc param set KEY VALUE --workspace NAME`（见 §9），不经过 `ecc.toml`。

### Workspace 生命周期：create、fork、archive、delete、reset

其余 `ecc workspace` 子命令在不执行 flow 的前提下管理声明生命周期：

```bash
ecc workspace create <NAME> [--path DIR] [--from STEP] [--to STEP] [--set KEY=VALUE...]
                                    # 创建并登记空的受管 workspace（不运行）
ecc workspace fork [SOURCE] [TARGET] [--from STEP] [--to STEP] [--bounded]
                                    # 从已有 workspace 的状态延续出新 workspace；
                                    # 不给 TARGET 时在终端中选择
ecc workspace archive <NAME>        # 标记归档：保留在磁盘上，但退出自动选择
ecc workspace delete <NAME> [--delete-directory]
                                    # 移除 manifest 条目；--delete-directory 同时删除文件
ecc workspace reset-flow <NAME>     # 清除持久化 flow 状态，下次 run 从头开始
ecc workspace reconcile-deletes     # 崩溃后收尾未完成的 workspace 删除
```

`delete` 保留目录时，项目会记录该目录是主动注销的。`project doctor --fix` 和
`project reconcile` 会保留注销状态。可以用 `workspace import` 显式重新登记保留的目录。

`reconcile-deletes` 面向整个项目，不需要选择工作区，也不接受 `--workspace`。
在项目根目录运行，或使用 `ecc workspace reconcile-deletes --project /path/to/project`
指定项目；项目中没有工作区或有多个工作区时都可以执行。该命令只处理有有效删除意图记录的
暂存目录：manifest 中仍有登记时恢复原目录，已移除登记时清理暂存目录；没有待恢复项时成功返回。

`create` 是 `ecc run` 在执行前所做创建动作的独立形式，供 GUI/自动化流程先登记 ID；
`--from/--to` 声明有界范围，`--set` 在创建时记录参数覆盖（与 `ecc run --set` 的
fresh-run 语义相同）。对已存在的 workspace，`create` 不会运行任何步骤：它只报告该
workspace（`status=refreshed`），已保存的流程保持不变，带 `--from/--to` 时也是如此；
带 `--set` 时以 `set_requires_fresh_run` 拒绝。`fork` 把源 workspace 连同其参数复制到 `<project>/<TARGET>`，
并在 `project.json` 中登记来源（`source_workspace_id`，以及含源 workspace 与 `--from`
步骤的 `branch_from`），源 workspace 保持不变。每个 workspace 只有一条线性 flow，
因此反复调整某一步骤就是一串 fork：fork、改参数、运行、比较，再从较好的那个继续 fork。`--from STEP` 会重置该步骤及后续步骤，保留此前
步骤的完成状态和输出。从选定输出继续时，应传入**下一个可运行步骤**；例如
`ecc workspace fork source trial --from pre_floorplan` 会保留 Synthesis 的输出。
不传 `--from` 或指定首步时，默认重置全部步骤，不复制待重置步骤的历史产物。

`--to STEP` 通常会创建有界流程，`home/flow.json` 只包含 `--from` 到 `--to` 的闭区间；未传 `--from`
时从源工作区的首步开始。如果 `harden` 是源流程的终点，`--to harden` 默认等同于省略 `--to`；
要强制裁剪范围，请加 `--bounded`。有界 fork 将入口所需的网表、DEF 和约束冻结到 `origin/`，
并移除范围外的步骤目录，只保留范围内步骤仍需读取的上游依赖目录（例如 STA 所需的 RCX 各角 SPEF）。例如，
`ecc workspace fork source trial --from pre_floorplan --to macro_placement`
只生成这两个步骤，并使用源 Synthesis 输出作为输入。

fork 结果中的 `mode` 表示全量重置（`full_reset`）、从指定步骤继续（`continuation`）或有界流程（`bounded`）。
`preserved_steps` 和 `reset_steps` 按流程顺序列出保留状态和重置的步骤。有界流程的 `preserved_steps`
为空，`reset_steps` 只列出所选范围；保留依赖目录不会把上游步骤加回流程。
使用同一 `--command-id` 重试相同请求时，返回首次提交的摘要。

fork 的快照使用目标 workspace ID，初始 revision 为 1。
随后可用 `ecc param edit --workspace trial` 或
`ecc param apply --workspace trial --set KEY=VALUE ...` 修改目标参数，不影响源 workspace。

例如，计划复用布线前的步骤时，在[项目调优](project-tuning.md)中先核对 `parameters.preview.firstAffected`。
只有最早影响步骤确实为 `routing` 时，才适合以 `workspace fork --from routing` 验证这次布线修改。
在派生工作区应用参数后，`run --resume` 继续原范围，`run --from routing --to sta` 则只执行到 STA。
复用前应检查父工作区来源、保留步骤的代次、清单和产物路径。遇到 `Invalid committed design path`
时保留现场并排查来源。不要手工改写 `.generations` 中已封存的 `rsp.json` 或绕过清单校验。

不给 TARGET 时（在终端中、文本输出），`ecc workspace fork [SOURCE]` 会询问缺少的部分：
源 workspace（列出各自的状态、已完成步骤数以及 fork 来源）、从哪一步重跑（`t` 还可选择
最后构建的步骤，相当于 `--to`）以及名称（建议一个未用的 `<SOURCE>-<n>`）。步骤表标出
fork 保留、重跑和不构建的步骤。确认页按 `y` 执行 fork，按 `e` 执行 fork 后立即在新
workspace 上打开参数编辑器（§9），其中只列出重跑步骤的参数，因此修改不会重置保留的步骤。
`--project DIR` 照常选择项目；项目中没有 workspace 时报 `workspace_fork_no_source`；给出的 SOURCE 无法 fork（没有 flow 步骤或
Engineering Snapshot）时报 `workspace_fork_source_unavailable`。
`--from`/`--to` 需要同时给出 SOURCE 与 TARGET；没有终端时报
`workspace_fork_requires_terminal`。脚本、agent 和 ECOS Studio 传 SOURCE 与 TARGET；
旧名称 `ecc workspace derive` 对它们仍然可用。`archive` 是让 workspace 退出自动选择的推荐方式
（不必手改 `project.json`）；`delete` 取消登记并可选删除目录。`delete` 保留下来的目录仍是磁盘上的一个
workspace：用同一个名字执行 `create` 或 `ecc run` 会把它连同已保存的状态重新登记；
想从空的 workspace 开始，请在删除时加 `--delete-directory`，或运行时加
`--overwrite`。已登记 workspace 的目录若已被删除，`delete` 直接去掉这条登记
（此时没有 revision 可校验）；`archive`、`reset-flow`、`refresh` 则报 `workspace_missing`，
并给出 `ecc workspace delete` 与 `ecc workspace create` 两条出路。自动化选项按需适用
（archive/delete/reset-flow 带 `--expected-revision`；创建/fork 类子命令带
`--command-id` 与 `--no-wait`；见 §5.1），对占用中的 workspace 执行变更会报
`workspace_busy`（退出码 20）。

```console
$ ecc workspace create trial
[status]
  workspace id: trial
  status: refreshed
  workspace: /tmp/gcd/trial
  run: ecc run --workspace trial

$ ecc workspace create trial    # 入口输入缺失时（create 与 run 一样校验入口输入）
[error]
  step_input_missing step_input_missing: design.rtl does not exist: /tmp/gcd/rtl/gcd.v
rc=1

$ ecc project baseline trial --reason "first experiment"
[status]
  project: baseline
  status: selected
  workspace: trial

$ ecc workspace fork trial branch_a --from placement
[status]
  workspace id: branch_a
  status: forked
  source workspace id: trial
  workspace: /tmp/gcd/branch_a
  workspace revision: 1
  run: ecc run --workspace branch_a
```

### 工作区检查与执行设置

`ecc workspace list` 列出项目登记的工作区。用 `ecc workspace check NAME` 检查流程输入与运行环境。
先通过 `ecc workspace repair NAME --action ACTION --dry-run` 预览修复并核对报告，再用 `--apply` 应用。
`ecc workspace execution NAME` 查看执行设置，用 `--step-subprocess` 或 `--no-step-subprocess` 开关并行检查并保留已有结果。

## 8.6. flow — 查看已注册的 flow 目录

```bash
ecc flow list [--plain|--json]
ecc flow show <FLOW_ID> [--project DIR] [--plain|--json]
ecc flow validate [--flow FLOW_ID] [--project DIR] [--plain|--json]
ecc flow status [--enable STEP]... [--disable STEP]... [--insert lec@STEP]... [--remove lec@STEP]... [--project DIR] [--plain|--json]
ecc flow edit [--enable STEP]... [--disable STEP]... [--insert lec@STEP]... [--remove lec@STEP]... [--max-parallel-steps N] [--yes] [--project DIR] [--plain|--json]
```

`flow list` 以 `flow_step` 记录输出每个已注册 flow preset 及其有序步骤
（`rtl2gds`、`syn_sta`、`synthesis_lec`），含 `ordinal`、`skippable` 和
`default skipped` 标志——即 `ecc run --preset` 选择所用的同一目录。`skippable`
标记按设计可选的步骤（`diff_opt`、`timing_optimization`、`post_route_lec`）；只要
其余步骤仍能运行，任何步骤都可以跳过，`ecc flow status` 负责检查。`flow show
FLOW_ID` 只显示一个 preset（未注册的名字报 `unknown_flow`，退出码 2）。`flow
validate` 校验 flow 定义与步骤元数据，并对每个 flow 输出一条 `flow_validation`
记录；三者均为只读，不需要运行中的 workspace。

```console
$ ecc flow show rtl2gds
[result]
  record: flow_step
  flow id: rtl2gds
  step id: Synthesis
  ordinal: 0
  skippable: False
  default skipped: False
  ...                            # 依次列出 22 个步骤；diff_opt 为 skippable=True 且默认跳过

$ ecc flow validate
[status]
  record: flow_validation
  status: valid
  flow id: rtl2gds
  step count: 22
  ...                            # 其余 flow 各一条记录

$ ecc flow list --json
[
  {
    "record": "flow_step",
    "flow_id": "rtl2gds",
    "step_id": "synthesis",
    "ordinal": 0,
    "skippable": false,
    "default_skipped": false
  },
  ...
]
```

`flow status` 与 `flow edit` 作用于项目自身的步骤选择，和 `ecc param` 一样从 `ecc.toml` `[flow]`
读取。`[flow] skip_steps` 可以列出 rtl2gds 链上的任意步骤（接受 `synth`、`cts`、`TimingOpt`
等别名；未知步骤名仍被拒绝）。选择能否运行由各步骤的能力决定：必需的设计数据、可选的设计
数据及其产出：

- 启用的步骤缺少必需的设计数据属于配置错误：`ecc check`、`ecc run` 和 workspace 创建都会拒绝，
  修复提示会列出需重新启用的被跳过步骤（同时跳过 `legalization` 与 `timing_optimization` 时报
  `routing requires legal; enable timing_optimization or legalization`）。
- 步骤只缺少可选数据时以降级结果运行，并报 `flow_step_degraded` 警告（跳过 `cts` 时警告
  `route runs with degraded results without clock_tree; enable CTS`，sta、power_analysis、Harden
  同理；此后的布线/STA 使用 CTS 之前的理想时钟时序约束）。
- preset 的最后一步是 flow 目标，不能跳过（rtl2gds 为 Harden，syn_sta 为 Synthesis）；显式的范围
  起点（`params.toml [flow] start`、`ecc run --from`、`project.json` `start_step`）同样不能跳过。
  首步可以跳过：跳过 `synthesis` 后，运行从 `pre_floorplan` 进入，使用声明的
  `[design] netlist`；入口步骤的输入照旧检查。
- `lec` 不再是链上的步骤：LEC 以插入方式加入（见下文）。已有文件的 `skip_steps` 中仍列出的 `lec`
  会被忽略，不影响使用。
- 跳过签核检查步骤（drc、lvs、sta）即没有签核证据：`ecc signoff check` 将该门禁报告为
  `unknown`，绝不会报 pass。
- 已有 workspace 的 ledger 不会被重新过滤；新的选择只作用于下一次新建或 `--overwrite` 运行。

**插入 LEC 检查（`[flow] insert_steps`）。** 除了跳过步骤，选择还可以在某个构建设计的步骤之后插入
一次 LEC 检查：`insert_steps = ["lec@synthesis", "lec@cts"]`。LEC 不修改设计，其后的步骤仍读取它
之前那一步的输出，所以它可以跟在 `synthesis` 到 `routing` 之间的任何步骤之后（`synthesis`、
`pre_floorplan`、`macro_placement`、`post_floorplan`、`preplace`、`placement`、`diff_opt`、`diff_sizing`、
`cts`、`legalization`、`timing_optimization`、`routing`）；`filler` 之后已有 `post_route_lec`。其他步骤都不能插入：构建设计的步骤各运行一次，签核分析需要最终版图。重复插 buffer
不需要额外的步骤：`diff_opt` 自身会交替进行 sizing 与 buffering 轮次（`place.diff_optimization_flows`）。

- 每一项写作 `lec@STEP`，接受步骤别名（`lec@timing_opt`）。插入的步骤命名为 `lec@<step>`
  （`lec@timing_optimization`）；`ecc run --only`/`--from` 和 `ecc log` 使用这个名字。
- `lec@synthesis` 检查综合本身：把 Synthesis 读取的 RTL（其 filelist，否则其 RTL 文件）与综合后的
  网表比较。kepler-formal 只在时序等价检查中读取 RTL，因此该检查以 SEC 模式运行（`format: sv2v`、
  `verification: sec`），不施加复位序列，并像 Synthesis 一样定义 `SYNTHESIS`。修改 RTL 或其读取的任何文件
  （filelist 源文件、嵌套 filelist、include 的头文件）都会使证明失效（stale）。在我们的测试中，kepler-formal 的 SEC 能发现一个小型带寄存器
  设计的变异，但把 `gcd` 的三个手工 RTL 变异（其中一个把 16 位输出取反）判为与正确网表等价，因此该检查
  通过时，证据强度不如网表之间的检查。
- 其他插入的 LEC 把所跟步骤的网表（gate）与 `post_route_lec` 使用的 golden 网表比较：声明的
  `design.golden_netlist`，否则为综合映射后的网表，再否则为原始输入（组合等价检查）。
- 它使用 `[flow] lec_engine`（kepler-formal），与 `post_route_lec` 一样，未证明等价时会中止流程。
- 它与所跟的步骤同进退：跳过该步骤也就跳过这次检查；以该步骤结束的范围（`ecc run --to cts`）包含它，
  `ecc run --only cts` 则不包含。它本身不能作为范围的边界。
- 它属于 workspace 的 flow 目标（`home/params.toml` `[flow] insert_steps`）：增加或删除一项都会让已有
  workspace 报 `flow_mismatch`，需用 `--overwrite` 或新 workspace 应用。它在 `ecc.toml` 中声明。
  `project.json` 仍把 `LEC` 列为可跳过的步骤：workspace 条目声明的 `skip_steps` 若保留它，就运行
  `lec@synthesis`；以 `LEC` 结束的范围则以 Synthesis 加上该检查结束。ECOS Studio 目前还不识别其他
  插入的步骤（请用 CLI 查看）。
- 它的结果是其步骤 checklist 中的一项；只有 `post_route_lec` 会进入签核包。

**并行步骤（`[flow] max_parallel_steps`）。** 阶段号相同的步骤（`flow status` 的 `#` 列）是互相独立的
分析步骤，`ecc run` 会并行运行它们：新建运行、恢复运行和带 `--from` 的运行都是如此。从 ECOS Studio
发起的运行同样是 `ecc run`，因此也采用项目里的这个值；Studio 会把正在运行的步骤之一显示为当前步骤。
`max_parallel_steps` 就是这些步骤同时运行的上限，取正整数，默认 4；`1` 表示逐个运行。引擎的内存
限流仍在这个上限之下起作用：它为每个步骤至少预留 4 GB，并保留 20% 的可用内存（至少 1 GB）作为余量，
所以实际并行数可能比设置值更小。该值只在运行时从 `ecc.toml` 读取，不会写入 workspace，也不会改变已有
workspace 被视为选择了哪些步骤；修改它只影响下一次 `ecc run`，不影响已经运行过的内容。`ecc config`
会以 `flow.max_parallel_steps` 显示它。同一阶段中某个步骤失败时（advisory 步骤 `antenna_check`、`emir` 以 `incomplete`
结束除外），已在运行的同阶段步骤会运行完，该阶段其余步骤不再启动，run 在该阶段之后停止；报告的失败步骤是
按 flow 顺序第一个失败的步骤。Ctrl-C 不再启动新步骤，并停止所有正在运行的步骤的工具进程；与单独运行时被中断
的步骤一样，它们保持 `ongoing`，下一次 `ecc run` 会续跑它们（`ecc process cancel` 则把它们记为 `incomplete`）。
终端进度会为每个开始的步骤打印一行标题（`> step (tool)`），
为每个完成的步骤打印一行完成信息（`✓ step (tool) runtime`），所以同阶段步骤的输出行会交错出现。

`flow status` 为只读命令：以表格列出 preset 的步骤——勾选框、阶段号 `#`、步骤、工具、`After`、
`Gives` 与标记——随后列出错误与警告。`--enable`/`--disable` 以及 `--insert`/`--remove lec@STEP`
用于试算一个选择，不写入 `ecc.toml`。启用的步骤缺少必需设计数据，或 `ecc.toml` 缺少入口输入（如
`step_input_missing: pre_floorplan requires design.netlist`）时退出码为 1。

- `#` 是阶段号。编号相同的步骤可以并行：它们带字母后缀（`13a`…`13e`）和一条括号线
  （`┐ │ ┘`），表格下方附一行图例。并行只是引擎*可以*这样做，并不保证一定并行。阶段只按已启用的
  步骤计算，与一次新运行的分组一致，因此启用或禁用某个步骤会让其后的阶段重新编号；被禁用的步骤
  `#` 列为空（若落在某个并行阶段内，该行仍保留括号线）。`position` 是步骤在链中的固定序号。
  请始终用步骤名而不是编号指定步骤（`--enable`/`--disable`、`ecc run --from/--only`）。
  图例会写明项目的 `max_parallel_steps`：值大于 1 时为 `┐…┘ same number = can run in parallel, up to N at once`，
  值为 1 时为 `┐…┘ same number = independent steps; run one at a time (max_parallel_steps = 1)`。
  无论取值如何，阶段编号和括号线都照常显示。
- `After` 列出该步骤从哪些已启用的步骤获取设计数据，离它最近的排在最前。可选输入以暗色显示；
  没有任何已启用步骤能提供的需求写成 `(名称)`，例如 `(rtl)`。如果该步骤从某个上游取得的数据，
  已经由列表里另一个上游转手提供，这个上游就不再重复列出（`sta` 只列 `rcx`，不列 `rcx` 已经
  跟随的 `filler`，但仍列出 `cts`）。插入的 LEC 把它检查其网表的那一步排在最前（`lec@cts`：
  `CTS, Synthesis`）。
- `Gives` 是该步骤产出的设计数据。`check` 标记表示只做检查、不产出任何数据的步骤；`inserted`
  标记插入的 LEC；`optional` 与 `target` 含义不变。

`--json` 输出一条 `flow_status` 汇总（`flow`、`status` ok|warning|error、`enabled_count`、
`step_count`、`skip_steps`、`insert_steps`、`max_parallel_steps`），每个步骤一条 `flow_step`（`position`、`step`、`tool`、`enabled`、
`optional`、`target`、`requires`、`uses`、`provides`、`stage`、`slot`、`label`、
`parallel_with`、`after`、`needs`、`check`、`inserted`），以及 `flow_violation`（`severity`、`step`、
`missing`、`fixes`、`reason`）与 `flow_input`（`severity`、`step`、`reason`）记录。其中
`stage` 是阶段号（被禁用的步骤为 `null`），`slot` 是字母后缀（步骤独占一个阶段时为空），`label` 是两者拼接，
`parallel_with` 是同一阶段的其他步骤，`needs` 把每个必需或可选的数据映射到提供它的步骤
（没有已启用步骤能提供时为 `null`）。

文本输出被重定向到文件或管道时，不会按终端宽度折行，每个单元格保持在一行内。

```console
$ ecc flow status
rtl2gds · 21 of 22 steps enabled
     #      Step                 Tool           After                         Gives
───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  ...
[✔]  11     route                ecc            Timing optimization, CTS      routed
[✔]  12     filler               ecc            route                         filled
[✔]  13a ┐  lvs                  ecc            filler                                                 check
[✔]  13b │  drc                  ecc            filler                                                 check
[✔]  13c │  antenna_check         ecc            filler                                                 check
[✔]  13d │  post_route_lec         kepler_formal  filler, Synthesis                                      check · optional
[✔]  13e ┘  RCX                  ecc            filler                        parasitics
[✔]  14a ┐  sta                  ecc            RCX, CTS                                               check
  ...
┐…┘ same number = can run in parallel, up to 4 at once
✔ every enabled step has the design data it requires

$ ecc flow status --disable legalization --disable TimingOpt     # 退出码 1
  ...
✖ error: route requires legal; enable Timing optimization or legalization
```

`flow edit` 不带参数时在终端打开交互式勾选列表（需要可重绘的 TTY，即不能是 `TERM=dumb`，
且为文本输出，否则报 `flow_edit_requires_terminal`）：`↑/↓` 或 `j/k` 移动，`space` 切换（在插入的
LEC 上则删除它），`i` 在光标所在步骤之后插入一个 LEC，`←/→`（或 `-`/`+`）在列表任意位置减小/增大 `max_parallel_steps`，`enter` 保存，`q`/`esc` 取消。
该值取 1 到「4、当前视图中最大的阶段、编辑开始时的值」三者最大值之间；图例会随之重绘，没有并行阶段时
改为在表格下方用一行显示该值。每次切换都会实时重新检查，有错误的选择无法保存；最后一步显示为
`target`，不能取消勾选（跳过它的策略，例如 `syn_sta` 配 `skip_steps = ["synthesis"]`，编辑时它保持
勾选）。带 `--enable`/`--disable`/`--insert`/`--remove`/`--max-parallel-steps N`（N >= 1）时不打开列表、直接应用这些修改，
无效的选择会最先报告。只有明确指定时才会改变该值：`--disable CTS --yes` 写入的是项目当前的值。写入前，`flow edit` 会显示新的选择及其警告并请求确认：`y` 写入，`n`/`enter`/`q`
保持 `ecc.toml` 不变。`--yes` 跳过确认直接写入；没有终端时，这些参数必须带
`--yes`（否则报 `flow_edit_requires_confirmation`）。写入时把 `ecc.toml` `[flow]` 的
`preset`、`lec_engine`、`skip_steps` 和 `max_parallel_steps` 全部显式写出（包括默认值，保留注释），使该文件本身即可
说明所选步骤；插入了 LEC 时再写出 `insert_steps`（没有插入时删除该键）。`flow_edit` 记录列出
`enabled`/`disabled` 的步骤以及 `inserted`/`removed` 的 LEC。随后报告警告：`flow_step_degraded`、`flow_input_missing`、
`workspace_flow_mismatch`（已有 workspace 的 ledger 与新选择矛盾；用
`ecc run --workspace <id> --overwrite` 重跑，或用 `ecc run --workspace <new id>` 在新
workspace 中运行该选择。`ecc workspace fork` 不会应用新选择：fork 出的 workspace 沿用源
workspace 的步骤），以及
`project.json` 声明了不同策略时已有的 `skip_steps_shadowed`。`flow edit` 编辑的是 `ecc.toml`
`[flow]` preset 的步骤；未声明 preset 时（例如只在 `project.json` 中声明范围的 workspace，
`flow status` 仍可显示）报 `flow_target_missing`。

```console
$ ecc flow edit --disable CTS --enable diff_opt --yes
✔ wrote [flow] to /tmp/gcd/ecc.toml
  preset = rtl2gds · lec_engine = kepler_formal
  skip_steps = CTS
  max_parallel_steps = 4
  enabled: diff_opt
  disabled: CTS
! warning: route runs with degraded results without clock_tree; enable CTS
...                                   # sta、power_analysis、Harden 同理
```

## 9. param — 参数管理

```bash
ecc param list                      # 简明列表：旧参数 + 已显式覆盖的直配参数
ecc param list --step cts           # 查看一个步骤的完整已审核 schema
ecc param list --all                # 查看完整 schema（含所有模板直配字段）
ecc param show KEY                  # 查看单个参数（值/默认/来源/类型/范围/映射）
ecc param show KEY --json           # 核对 firstAffected 与 support
ecc param set KEY VALUE             # 写入 ecc.toml（保留注释与格式）
ecc param unset KEY                 # 移除覆盖，恢复默认值
ecc param diff                      # 只显示与默认值不同的参数
ecc param apply [--set KEY=VALUE...] [--unset KEY...]   # set/unset 的原子批量形式
ecc param edit [--workspace NAME] [--step STEP]        # 在终端中编辑，整批应用
ecc param set KEY VALUE --workspace NAME  # 仅修改指定 workspace，不写 ecc.toml
```

`list`、`show`、`diff` 另有 `--json`（记录数组视图）。`param apply` 把多个
`set`/`unset` 修改打包——默认项目作用域，或以 `--workspace NAME` 指定一个
workspace——整批落地为一次原子更新和一次失效；批内任一校验失败则什么都不写。
workspace 作用域下 `--step STEP` 进一步把批次限制为该步骤可配置的参数（否则报
`parameter_not_applicable`），并把不带步骤的按步骤键补全为该步骤（`--step placement --set place.target_density=0.7`）；`--expected-revision`/`--command-id`/`--no-wait`
承载自动化契约（见 §5.1）。

当已发布的步骤产物已经包含本次修改时，可用
`ecc param apply --workspace NAME --step STEP --set KEY=VALUE --commit-step-output`。
所选步骤必须已成功，且是这批修改最早影响的步骤。ECC 保留该步骤的有效产物，
只把后续步骤标为待运行。

`param edit` 是 `param apply` 的交互形式，作用于项目（`ecc.toml`），或以
`--workspace NAME` 作用于一个 workspace。它先列出参数组（各组参数数、覆盖数和待保存
修改数），再列出组内参数的值、基准值（默认值，或该 workspace 自身覆盖之前的值）以及
类型与范围；`--step STEP` 直接打开某一步骤的组。回车编辑值，按 `--set` 的解析方式即时
校验；`u` 把覆盖恢复为基准值（或撤销待保存的修改）；`/` 按名称过滤；`←`/esc 返回参数组；
`s` 保存。待保存的修改以 `当前值 → 新值` 列出，按 `y` 才经由 `param apply` 应用，因此
校验、写入和步骤失效与批量命令完全一致。workspace 只列出可原地修改的参数（不含
`pdk.*`，且仅限其 flow 中的步骤）。没有终端时报 `param_edit_requires_terminal`；脚本和
agent 使用 `param apply`。

通用选项：`--project DIR`、`--plain`。`list`、`show`、`set`、`unset` 和 `diff` 还接受 `--workspace NAME`。此时参数写入该 workspace 的 `home/params.toml`（不写 `ecc.toml`），刷新其生成配置，并将参数所属步骤及其后缀标记为待执行（workspace 级参数则从读取其任一目标配置的最早 flow 步骤开始）；后续 `ecc run --workspace NAME` 从该步骤继续。workspace 局部设置会记录到 `workspace_param_overrides`（含修改前的 `baseline`）——`param diff --workspace NAME` 与该 baseline 对比，`param unset KEY --workspace NAME` 恢复 baseline。只有 `ecc param list --all` 中的已审核参数可局部设置，且按步骤取值所属的步骤必须存在于该 workspace 的持久化 flow 中（否则报 `unknown_flow_step`，例如对只有综合的 workspace 设 `placement:place.target_density`）；`pdk.*` 路径字段仍需修改 `ecc.toml` 后执行 `ecc workspace refresh`：

```console
$ ecc param set design.frequency_mhz 150 --workspace default --plain
param=design.frequency_mhz value=150.0 status=set source=workspace workspace=default from_step=Synthesis invalidated_steps="[\"Synthesis\"]"

$ ecc param list --workspace default      # workspace 作用域：只列局部覆盖
    design.frequency_mhz           150.0  (workspace)

$ ecc param show design.frequency_mhz --workspace default
  design.frequency_mhz
    value          150.0
    source         workspace

$ ecc param diff --workspace default --plain
param=design.frequency_mhz value=150.0 baseline=100.0 source=workspace workspace=default

$ ecc param unset design.frequency_mhz --workspace default --plain
param=design.frequency_mhz value=100.0 status=unset source=workspace workspace=default from_step=Synthesis invalidated_steps="[\"Synthesis\"]"
```

```console
$ ecc param list
  design
    design.frequency_mhz           100.0  (ecc.toml)
  floorplan
    floorplan.core_util            0.4
    floorplan.core_margin          [2, 2]
    floorplan.aspect_ratio         1.0
  cts
    cts.max_fanout                 32
  place
    place.target_density           0.4
    place.stop_overflow          0.1
    place.cell_padding_sites           1
    place.routability_opt_flag          1
  route
    route.bottom_layer             MET2
    route.top_layer                MET5
  sta
    sta.max_paths                  1000

$ ecc param set placement:place.target_density 0.65
  set placement:place.target_density = 0.65 (ecc.toml)

$ ecc param set place.target_density 0.65     # 按步骤参数必须带步骤
[error]
  parameter_step_required place.target_density is set per step; name one of: placement
  param: place.target_density
rc=1

$ ecc param set cts.skew_bound 0.05
  set cts.skew_bound = 0.05 (ecc.toml)

$ ecc param set pdk.tech prtech/techLEF/N551P6M_ecos.lef
  set pdk.tech = prtech/techLEF/N551P6M_ecos.lef (ecc.toml)

$ ecc param diff
  placement:place.target_density 0.65 (was 0.4, ecc.toml)

$ ecc param show placement:place.target_density
  placement:place.target_density
    value          0.65
    default        0.4
    source         ecc.toml
    type           float
    applies        placement
    config target  dreamplace:target_density
    description    Target placement density
    range          [0.1, 1.0]
    ...

$ ecc param set route.top_layer MET9     # 非法取值
[error]
  invalid_value value 'MET9' not in allowed choices ('MET2', 'MET3', 'MET4', 'MET5', 'MET6') for route.top_layer
  param: route.top_layer
rc=1
```

`set` 会在 `ecc.toml` 末尾维护对应分组表；`unset` 后表被清理：

```toml
[params.step.placement.place]
target_density = 0.65

[params.floorplan.die_builder]
mode = "die_size"

[pdk.overrides]
tech = "prtech/techLEF/N551P6M_ecos.lef"
```

`ecc param show KEY --json` 和 `ecc param list --all --json` 返回 `firstAffected` 和 `support`。前者按所选流程给出最早受影响的步骤。后者记录原生支持的依据与调优资格。已登记的参数可能未被工具读取。详见[项目调优](project-tuning.md)。

旧的语义参数（13 个）保持原有名称和含义；所有工具模板中经过审核的静态字段均由每个步骤的 `config_params/*.py` schema 提供。用 `ecc param list --step <step>` 或 `ecc param list --all` 获取当前版本的完整清单和类型；列表与对象值必须使用 JSON 字面量，例如 `ecc param set cts.routing_layer '[4, 5]'`。

以下是旧的语义参数：

| 参数 | 类型 | 默认值 | 约束 | 生效步骤 |
|---|---|---|---|---|
| `design.frequency_mhz` | float | 100.0 | [1e-6, 10000] MHz | synthesis |
| `floorplan.core_util` | float | 0.4 | [0.01, 1.0] | floorplan |
| `floorplan.core_margin` | list[float] | [2, 2] (sg13g2: [17.5, 17.5]) | — | floorplan |
| `floorplan.aspect_ratio` | float | 1.0 | [0.1, 10.0] | floorplan |
| `cts.max_fanout` | int | 32 | [1, 200] | cts |
| `place.target_density` | float | 0.4 | [0.1, 1.0] | placement |
| `place.stop_overflow` | float | 0.1 | [0.0, 1.0] | placement |
| `place.cell_padding_sites` | int（site 数） | 1 | [0, 64] | placement |
| `place.routability_opt_flag` | int | 1 | {0, 1} | placement |
| `route.bottom_layer` | str | MET2 | MET1–MET5 | routing |
| `route.top_layer` | str | MET5 | MET2–MET6 | routing |
| `sta.max_paths` | int | 1000 | [1, 100000] | sta |

优先级：CLI `--set` > `ecc.toml` `[params.*]` > 模板默认值。`pdk.*` 路径参数写入 `[pdk.overrides]`：`pdk.tech`、`pdk.lefs`、`pdk.libs`、`pdk.gds`、`pdk.mapping_file` 相对 `pdk.root` 解析，`pdk.sdc` 和 `pdk.spef` 相对项目目录解析；六者都会校验文件。

### IO 电源到核心电网的连接

带 IO cell 的顶层可通过参数接口启用专用 IO-to-core 电源连接：

```bash
ecc param set floorplan.pdn_generator.io_core_connect \
  '{"enable":true,"fail_on_unresolved":true}' --project /path/to/project
```

此 JSON 对象传给两个 floorplan 阶段。省略 `nets` 时使用核心 POWER/GROUND
电源对，省略 `pin_layers` 时使用配置的 stripe 层。多电源域设计需明确设置
`core_power_net` 和 `core_ground_net`；不要把独立 IO 电源加入核心连接列表。
默认不启用。设置 `fail_on_unresolved` 后，无法完成连接时 iFP 会报错。
仍需检查物理 LVS 报告：IO filler 的电源几何及电源环连续性也必须正确。
修改已有 workspace 时加上 `--workspace NAME`，并重跑受影响的 floorplan
和下游步骤。

## 9.5. macro — 手动宏单元摆放

```bash
ecc macro set INSTANCE --x X --y Y --orient ORIENT [--project DIR] [--workspace NAME] [--plain]
ecc macro remove INSTANCE [--project DIR] [--workspace NAME] [--plain]
ecc macro import PATH [--project DIR] [--workspace NAME] [--commit-step-output] [--expected-revision N] [--command-id TEXT] [--no-wait] [--plain]
ecc macro show [--project DIR] [--workspace NAME] [--plain]
```

使用 `ecc macro import PATH --workspace NAME --commit-step-output` 时，导入的摆放结果会替换
已成功的 `macro_placement` 步骤的产物。ECC 核对生成的 Tcl 文件与摆放结果是否一致，
摆放变化时只把后续步骤标为待运行。

`macro_placement` 由 `ecc` 执行（插入 `lec@synthesis` 时目录为 `04_macro_placement_ecc/`）。默认的 `macro.engine = "ifp"` 使用原生 C++ iFP，在 CPU 上为 SRAM 等硬宏执行考虑设计规则（DRC）的解析式摆放。此步骤无需 GPU 或 DreamPlace。若要使用 DreamPlace，可执行 `ecc param set macro.engine dreamplace --workspace default`，或在 `ecc.toml` 的 `[params]` 下设置 `macro.engine = "dreamplace"`。后续标准单元布局等步骤使用 DreamPlace。

通过 `ecc macro`、Chip Viewer 或 `ecc.toml` 设置的 `macro.placements` 列表非空时，ECC 跳过两种自动引擎，照常加载和保存设计，保留生成的 `config/macro_location.tcl`。`post_floorplan` 按文件中的微米坐标将宏固定为 `fixed`，使用配置的 halo 和阻挡设置。

方向取值 `R0`、`R90`、`R180`、`R270`、`MX`、`MY`、`MX90`、`MY90`；同一实例重复 `set` 为原地更新。`import` 解析 `placeInstance` 交接文件（微米、R 记法，跳过注释与 `setInstancePlacementStatus` 行）并**整表替换** `macro.placements`；空文件等于清空参数，畸形语句整体报错不写入。

与 `ecc param` 相同的两种 scope：

- 项目（默认）：写入 `ecc.toml` `[params.macro]`，在下一次新建 workspace（`ecc run` / `--overwrite`）或 `ecc workspace refresh` 时渲染进 Tcl；
- `--workspace NAME`：写入该 workspace 的 `home/params.toml`，默认立即重生成 `config/macro_location.tcl`，并把 `macro_placement` 及其后缀标记为待执行，之后 `ecc run --workspace NAME` 从 `macro_placement` 续跑。

`ecc macro show --workspace NAME` 额外解析现有 `config/macro_location.tcl` 并输出 `file_placements` 与 `diverged`（文件与参数是否一致），便于发现手改文件或导入未落盘的差异。

```console
$ ecc macro set u_ram0 --x 10 --y 20.5 --orient R0
[status]
  param: macro.placements
  instance: u_ram0
  x: 10.0
  y: 20.5
  orientation: R0
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}]
  status: set
  source: ecc.toml

$ ecc macro set u_ram1 --x 150 --y 20.5 --orient MY
$ ecc macro show
[result]
  param: macro.placements
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}, {'instance': 'u_ram1', 'x': 150.0, 'y': 20.5, 'orientation': 'MY'}]
  source: ecc.toml

$ ecc macro remove u_ram1
[status]
  param: macro.placements
  instance: u_ram1
  placements: [{'instance': 'u_ram0', 'x': 10.0, 'y': 20.5, 'orientation': 'R0'}]
  status: removed
  source: ecc.toml
```

在已有 workspace 上调整宏位置并重跑受影响片段：

```bash
ecc macro set u_ram0 --x 120.0 --y 80.0 --orient MY --workspace default
ecc run --workspace default                 # 从 macro_placement 续跑，下游步骤一并重跑
ecc macro remove u_ram0 --workspace default # 未强制手摆时，删空后恢复所选自动引擎
```

把一份现成的 `macro_location.tcl`（例如另一工程或 Chip Viewer 手摆导出的文件）导入为手工摆放：

```bash
ecc macro import /path/to/macro_location.tcl --workspace default
ecc macro show --workspace default          # file_placements 与 placements 一致、diverged 为 False
ecc run --workspace default                 # 跳过自动宏摆放，post_floorplan 按文件提交宏
```

实例名必须存在于设计中，且必须列出全部硬宏——`post_floorplan` 会按缺失实例名报错；`macro_location.tcl` 是生成物，不支持手工编辑（未设置该参数时重跑 `macro_placement` 会重新生成）。交接文件格式与三阶段 floorplan 细节见 [floorplan-flow.cn.md](floorplan-flow.cn.md)，参数说明见[配置参考 §1.5](ecc-config-ref.cn.md)。

## 10. pdk — PDK 路径配置

ICS55 可使用受管的 9T 安装目录，也可使用已补齐资源的主线 v2 仓库。若目录包含 `VERSION` 文件，其内容必须是 `ics55-v2`。

项目优先使用 `ecc.toml` 的 `[pdk] root`。该字段为空或缺失时，依次读取
`ECC_PDK_ROOT`、`CHIPCOMPILER_ICS55_PDK_ROOT`，使用首个非空变量。如果它指向无效目录，
请修正或清空该变量。项目外的 `ecc pdk show` 和 `ecc pdk verify` 直接读取这两个变量。
未选定目录时，两条命令均报 `pdk_root_unavailable`，退出码为 1。

`ecc pdk set-root DIR` 将已有目录的绝对路径写入 `ecc.toml`，资源不全时也会保存路径并提示缺失内容。
`ecc pdk unset` 删除项目的根目录设置，后续命令重新读取环境变量。有 `project.json` 时，
两条命令会同步更新项目记录。已有工作区继续使用创建时保存的路径。

下列四个子命令都支持 `--project DIR` 和 `--plain`。`show` 和 `verify` 还支持 `--json`。

```bash
ecc pdk set-root ~/pdk/icsprout55-pdk   # 接入已就绪的 PDK checkout
ecc pdk show                             # 查看生效目录、来源和内容检查结果
ecc pdk show --json                      # 同上，JSON 记录数组
ecc pdk verify                           # 只读校验解析出的 PDK 内容，不修改配置
ecc pdk verify --root ./pdk --pdk ics55 --json
ecc pdk unset                            # 删除项目设置，恢复使用环境变量
ecc pdk set-root /bad/path               # → [error] invalid_pdk_path（目录不存在）
```

选定目录后，`show` 会报告内容检查结果，资源不完整时仍可返回 0。
`verify` 在校验失败时返回 1，适合用于 CI。ICS55 默认校验 `standard` 档。
在项目内直接运行 `ecc pdk verify` 还会检查当前流程所需的资源。

`ecc pdk verify --root DIR` 只检查指定目录，忽略项目配置及其覆盖项，也不会修改项目。
使用 `--root` 或在项目外运行时，若未指定工艺，ECC 会检查目录中是否存在
`libs.ref/sg13g2_stdcell/`，存在时选择 `sg13g2`，否则选择 `ics55`。
这两条命令需要先确定目录，才能识别工艺。

```console
$ ecc pdk set-root ~/pdk/icsprout55-pdk
[status]
  pdk: set-root
  status: set
  path: /home/user/pdk/icsprout55-pdk
  config: ecc.toml
  check: ecc check
```

用 `ecc pdk set-root` 设置根目录。单独指定 `pdk.tech`、`pdk.lefs`、`pdk.libs`、`pdk.gds`、
`pdk.mapping_file`、`pdk.sdc` 或 `pdk.spef` 时，`ecc param set KEY VALUE` 将其写入 `[pdk.overrides]`。

`ecc pdk inspect [--pdk NAME] [--json]` 读取当前 PDK 的几何与映射参考数据。

## 11. signoff — 签核包

`ecc signoff export` 需要就绪的 Harden 签核包。`ecc signoff inspect` 可审阅尚未完成的 workspace。两个子命令都接受 `--project DIR` 与可选的受管 `--workspace NAME`，以及 `--plain`。

### 11.1 inspect — 就绪度审阅

```bash
ecc signoff inspect [--project DIR] [--workspace NAME] [--plain|--json]
```

刷新已完成步骤的 analysis 与 `home/checklist.json` 后，输出签核包的就绪状态（`ready / attention / blocked`）、七个分组（initial/config/harden/final_design/sta/spef/reports）与风险清单。**blocked 也返回 rc=0**（检查是建议性的，门禁在 export）：

```console
$ ecc signoff inspect --workspace default
[signoff]
  status    : blocked
  workspace : default
  export    : ecc signoff export -o <path>
  report    : ecc report summary

  groups:
    initial        ready      (2/2)
    config         ready      (3/3)
    harden         blocked    (1/3)
    sta            blocked    (3/6)
    ...

  risks:
    [blocked] Harden signoff requirements block export
              Current-output analysis refresh failed: ...
```

### 11.2 check — 只读质量门禁

```bash
ecc signoff check [--profile rtl2gds] [--project DIR] [--workspace NAME] [--plain]
ecc signoff check --json
```

`check` 不刷新分析、不启动 EDA、不写入 workspace，只读取当前 flow、QoR、checklist
和 DRC/LVS/STA 证据，返回统一 gate 状态：`pass`、`fail` 或 `unknown`。缺少证据不会
被当作通过；总体状态只在全部必需 gate 为 `pass` 时为 `pass`，任一必需 gate 失败为 `fail`，
其余情况为 `unknown`。首版 `rtl2gds` profile 包含 `flow_complete`、`qor_available`、
`checklist_ready`、`drc_clean`、`lvs_clean`、`sta_setup_clean` 和 `sta_hold_clean`。

`--json` 返回记录数组，每个 gate 使用统一字段：`gate`、`required`、`status`、`reason`、
`source`、`failed_items`、`violation_count`、`stale` 和 `provisional`；artifact gate
还可能包含 `bytes` 与 `sha256`。`physical_signoff` profile
额外检查 `lec_proven`、`final_gds_available` 和 `final_netlist_available`：

```bash
ecc signoff check --profile physical_signoff --json
```

`lec_proven` 通过 `lec_result_status()` 重新核验 `post_route_lec` 证明。以证明所在的
workspace 为相对路径基准，按执行链确定 golden 和 gate 网表，逐一核对路径、字节数和
SHA-256。缺少身份字段、输入变更或被删除都会导致门禁失败（`lec_stale`、`stale=true`，
退出码 `6`）。继承证明时，当前物理网表和本地指定或综合的 golden 还必须与证明中的
对应网表内容一致。缺少或无法唯一定位证明时返回 `unknown`。两个 artifact 门禁独立
检查 Harden GDS 和 gate 网表文件是否存在且非空，文件可用不代表等价性成立。
若无需执行 LEC（例如最近的声明为 `Skipped`），`lec_proven` 显示为 `unknown`、
`reason=lec_not_required`、`required=false`。此时仍检查最终 filler 网表，不读取旧证明。

`physical_signoff` 的总体
结果只由物理签核必需 gate 决定；QoR 和 checklist 作为信息 gate 输出，字段
`required=false`，不会因缺少 QoR 单独阻断物理签核判断。

gate 结果是当前已保存证据的判断，不等同于 tapeout 批准。未知 profile 返回
`unknown_signoff_profile`，参数错误退出码为 2，workspace/读取失败遵循公共 CLI 错误契约。

### 11.3 export — 导出签核包 tar.gz（有门禁）

```bash
ecc signoff export -o <path>.tar.gz [--include-debug] [--additional-files -] [--project DIR] [--workspace NAME] [--plain]
```

`--additional-files -` 从 stdin 读取一个 tar 流，把其中的普通文件一并嵌入导出包
（只接受相对 POSIX 路径；最多 256 个条目、单文件 16 MiB、总量 64 MiB——这是
ECOS Studio 附加用户自选文件的通道）。路径若已被导出包占用（交付物、`manifest.json`
或包内任何其他文件），该文件会被拒绝并报 `invalid_additional_files`：附加文件只能
加入导出包，不能替换其中已有的内容。该命令还接受自动化选项
`--expected-revision` 与 `--no-wait`（见 §5.1）。

直接指定已有 workspace 时，例如：

```bash
ecc signoff export --project /path/to/gcd --workspace default -o /path/to/gcd_signoff_package.tar.gz
```

与 GUI「导出签核包」同源：刷新分析 → 收集 initial/config/harden/final 全部交付物 → 原子落盘 `<design>_signoff_package.tar.gz`。就绪度不足时拒绝导出（不产生残档）：

```console
$ ecc signoff export -o gcd.tar.gz --project gcd
[error]
  signoff_incomplete signoff package is incomplete: quality.drc.clean, artifact.lvs.report, ...
  inspect: ecc signoff inspect
rc=1

$ ecc signoff export -o gcd.tar.gz --project gcd     # 就绪后
[export]
  signoff: export
  status: exported
  path: /abs/path/gcd.tar.gz
```

### 11.5 可复现证据导出、sweep 与诊断

`reproducible` 与 `diagnose` 的命令契约：

| 命令 | 必需参数 | 可选参数 | 用途 |
|---|---|---|---|
| `ecc reproducible export` | `--output PATH` | `--project DIR`、`--workspace NAME` | 为 workspace 导出只读证据包 tar.gz；直接输出 JSON |
| `ecc reproducible inspect` | `--package PATH` | `--files`、`--type all\|rtl\|config\|flow\|checklist\|signoff`、`--json` | 离线查看包内容，可按文件类型筛选；始终输出 JSON |
| `ecc reproducible verify` | `--package PATH` | `--json` | 校验包 schema、SHA-256 与 fingerprint；始终输出 JSON |
| `ecc reproducible report` | `--package PATH` | `--json` | 汇总文件、fingerprint、输入、runtime 与校验状态；默认 TEXT |
| `ecc diagnose run` | — | `--project DIR`、`--workspace NAME`（默认 `default`）、`--json` | 一条命令汇总 flow、checklist、QoR、缺失 artifact 与恢复建议；默认 TEXT |

实验命令组不提供 `--plain`。直接输出 JSON 的命令仍保留上表列出的选项；`sweep show` 与 `reproducible inspect/verify` 即使传入 `--json` 也始终输出 JSON。真实输出示例：

```console
$ ecc reproducible export --workspace trial --output evidence.tar.gz
{
  "file_count": 19,
  "package": "/path/to/evidence.tar.gz",
  "status": "success"
}

$ ecc reproducible verify --package evidence.tar.gz
{"errors": [], "package": "/path/to/evidence.tar.gz", "status": "pass"}

$ ecc diagnose run --workspace trial --json
{
  "checklist": {"blocked_count": 27, "blocked_items": ["artifact.synthesis.netlist", "..."], "status": "blocked"},
  "errors": [],
  "flow": {"failed_steps": [], "status": "unstart"},
  "missing_artifacts": [],
  "next_actions": [
    "ecc report checklist --project /path/to/project --workspace trial",
    "ecc run --project /path/to/project --workspace trial --resume"
  ],
  "project": "/path/to/project",
  "qor": {"available": false, "score": "unknown"},
  "status": "blocked",
  "workspace": "/path/to/project/trial"
}
rc=6                        # 诊断为 failed 或 blocked 时退出码 6（见 §1 退出码表）
```

创建确定性的参数 sweep。重复使用 `--param` 定义笛卡尔积；候选记录保存在 `experiments/<name>/`，不会修改项目 manifest 或 baseline workspace。sweep/explore 的完整参考——计划与结果 schema、执行隔离、排序规则——见 [Sweep 参考手册](ecc-sweep-ref.cn.md)：

```bash
ecc sweep create --project /path/to/project --name density --param floorplan.core_util=0.60,0.65 --param cts.skew_bound=0.08,0.10
ecc sweep list --project /path/to/project                  # 已有 sweep 名称的 JSON 数组
ecc sweep show --project /path/to/project --name density    # sweep 计划（sweep.json）
ecc sweep run --project /path/to/project --name density [--max-candidates N]
ecc sweep compare --project /path/to/project --name density # candidate | flow | steps | checklist | violations | qor | exit | parameters
ecc explore rank --project /path/to/project --name density
ecc explore promote --project /path/to/project --name density --candidate candidate_0002
```

`--max-candidates N` 把 `sweep run` 限制为计划的前 N 个候选（适合对大笛卡尔积先做
一轮冒烟）。`sweep run` 可续跑：已有四种状态之一的结果记录且 workspace 存在时直接复用，
不重跑，也不重新采集证据。`sweep show` 与 `explore rank` 直接输出 JSON；`sweep compare`
默认输出人类可读表格，可用 `--json` 切换为 JSON。它们都是 `results.json` 的只读视图；
排序为 passed 优先、QoR 分数降序。候选模式的 `explore promote` 只检查缓存结果行及其
`passed` 状态，然后写入 `experiments/<name>/winner.json`，不会重新校验当前证据。需要按
当前完整 flow、checklist、signoff、metric registry、参数和 snapshot 重新核验时，应使用
`explore promote --pareto --objective ...`：Pareto 模式成功导出时总会写 `pareto.json`，
只有显式传 `--candidate` 或 `--weights` 才写 `winner.json`；没有经核验的前沿时退出 `7`。

当前版本以确定性和证据留存为主，暂不提供自动优化、分布式调度、多 SDC 或自动替换 baseline workspace。

可复现导出包现在包含 ECC runtime 版本、文件集合 fingerprint，以及项目配置的 fingerprint
（`inputs`）和该 workspace 创建时所用设计输入的 fingerprint（`design_inputs`：其 `origin/`
下的 RTL 与时序文件，只记录 fingerprint，不打进包里）。sweep 计划包含稳定的 `plan_fingerprint`，因此可以排除创建时间后比较两个
参数计划是否一致。

`ecc reproducible verify` 会审计包 schema、manifest 条目类型和重复路径、归档文件大小、
SHA-256、整体文件 fingerprint、输入 fingerprint 以及不安全归档路径。manifest 或证据被
篡改时返回退出码 `6`。

可复现 manifest 还会记录 ECC、ECC-Tools、DreamPlace、Yosys、Sizer、KLayout 以及 PDK 的
标识和存在性信息，便于比较不同环境生成的证据包。

可复现证据包可以复制到其他目录后独立校验；`inspect` 和 `verify` 使用包内 manifest，
不要求导出时的原始项目路径仍然存在。

无需原始 workspace 也可以离线查看证据包：

```bash
ecc reproducible inspect --package evidence.tar.gz --files --json
ecc reproducible report --package evidence.tar.gz --json
```

报告会汇总文件、fingerprint、输入、runtime 元数据和校验状态。

离线报告支持可读文本输出和文件类型筛选：

```bash
ecc reproducible report --package evidence.tar.gz
ecc reproducible inspect --package evidence.tar.gz --files --type checklist --json
```

支持的类型包括 `all`、`rtl`、`config`、`flow`、`checklist` 和 `signoff`。

离线报告还会从证据文件汇总 flow 状态、checklist 状态、QoR 和 checker 违例数。缺失或旧
格式证据统一显示为 `unknown`，不会误判为通过。

离线摘要字段现在包含证据 `sources` 和 `reasons`（`ok`、`missing`、`invalid`）；无法评级时，
摘要值仍显示为 `unknown`。

CI design matrix 的每个 design leg 会在产品 flow 后执行轻量打包 CLI smoke。smoke 使用隔离的
临时证据 workspace，检查 reproducible export、verify、report 和 sweep 计划生成，不会重复执行
第二次完整 EDA flow。

CI 打包 smoke 可以接收 E2E 输出目录。发现真实 `home/flow.json` 时，会额外针对真实 workspace
验证 `status`、reproducible export 和 verify；未发现时继续执行隔离的契约 smoke，不会误阻断 CI。

在比较或 promote candidate 前可以先校验 sweep 完整性：

```bash
ecc sweep verify --project /path/to/project --name density_test
```

命令只检查 plan fingerprint、结果成员是否唯一、候选参数是否完全一致、workspace 目录是否
存在以及结果是否缺失。完整性错误返回退出码 `6`。它不审计步骤状态、QoR 有效性、signoff、
checklist 内容或结果字段类型。候选模式的 `explore promote` 同样信任缓存结果行；需要按当前
证据重新校验并排除过期候选时，应使用 Pareto promote。

可以将排序后的 sweep 结果导出为 CI artifact、GUI 或表格使用：

```bash
ecc explore export --project /path/to/project --name density_test --format csv --output density.csv
ecc explore export --project /path/to/project --name density_test --format markdown
```

支持 `json`、`csv` 和 `markdown` 三种格式。未提供 `--output` 时内容写到 stdout；提供
`--output` 时写入文件，并在 stdout 输出一行 JSON 状态，包含 `status`、`format` 和解析后的
输出路径。

打包 CI smoke 还会校验 sweep 结果完整性，并将排序结果导出为 JSON、CSV 和 Markdown，文件会
上传到对应 design 的 `cli-contract` 证据目录。

可以使用一个命令诊断 workspace：

```bash
ecc diagnose run --project /path/to/project --workspace ws_0012 --json
```

结果会汇总 flow 状态、失败 step、blocked checklist、QoR 可用性、缺失 artifact 和恢复建议。
诊断为 failed 或 blocked 时返回退出码 `6`。

打包 CLI smoke 接收到 E2E 输出目录并发现真实 workspace 后，还会执行 `diagnose run`、
`report step`、`report project` 和 `signoff check`。对应 JSON 证据会写入该 design 的
`cli-contract` artifact 目录：`diagnose.json`、`report-step.json`、`report-project.json` 和
`signoff.json`。signoff 的质量失败允许返回 `6` 或 `7` 并保留证据；CLI 参数或运行错误仍会
使 smoke 失败。
隔离的打包 smoke 还会创建确定性的 candidate 结果证据，实际执行 `sweep verify`，并验证
`explore export` 的 JSON、CSV 和 Markdown 格式，不会再次启动 EDA flow。
该检查比较完整导出内容与 compare 矩阵，覆盖非法字段拒绝以及 blocked/failed/unknown
不可 promote。真实 E2E workspace 会通过隔离的缓存候选执行 `sweep run` 采集，
校验 step state、总体 QoR、signoff 退出码，并生成 `real-sweep-verify.json` 和
`real-sweep-results.json`；原 workspace 保持只读。续跑复用缓存行，不会重新采集 step
状态、checklist 或 QoR；`qor_score` 取 workspace 中任一 JSON 文件里第一个
`qor_score`/`score`/`ppa_score` 数值。signoff 退出码 `7` 本身不构成失败，记录状态按
[Sweep 参考手册](ecc-sweep-ref.cn.md#7-结果契约resultsjson)的规则推导。

诊断和离线证据摘要支持从 `flow.json` 的 step `state` 推导 flow 状态，读取真实 checklist 的
`checklist/state/blocked/policy` 字段，以及 QoR 的 `scalar_summary.score`；旧简化格式仍可读取。
signoff 的 QoR gate 使用同样的分数读取规则。缺失、未评级或无效分数不会被视为可用 QoR，
损坏 checklist 不会被诊断为 passed；执行完成与 checklist blocked 会分别报告。

## 12. report — 设计总结、QoR 总分、checklist、步骤证据与项目调优

```bash
ecc report summary [-o PATH] [--project DIR] [--workspace NAME] [--plain]
ecc report qor [--compare BASELINE] [-o PATH] [--project DIR] [--workspace NAME] [--plain|--json]
ecc report tuning [--project DIR] [--workspace ID] [--compare ID] [--plain|--json]
ecc report checklist [-o PATH] [同样的 selector 与输出选项]
ecc report step    [STEP] [--section feature|analysis|checklist|outputs]... [同样的 selector 与输出选项]
ecc report snapshot --output PATH [--project DIR] [--workspace NAME] [--plain|--json]
ecc report project [--project DIR] [--plain|--json]
```

### 12.1 summary — 文本设计总结报告

生成与 GUI「导出报告（文本）」同版式的设计总结（8 个分区：物理/时序/时钟/多 corner/绕线/功耗/验证/执行成本），默认写入 `<workspace>/signoff/<design>_design_summary.txt`：

```console
$ ecc report summary --project gcd
[status]
  report: summary
  status: written
  path: /path/gcd/default/signoff/gcd_design_summary.txt
  design: gcd
  bytes: 3789
  view: cat /path/.../gcd_design_summary.txt
```

报告节选（缺数据的指标显示 `—`，条件行自动折叠）：

```
===================  ECOS STUDIO — DESIGN SUMMARY REPORT  ====================
Design Name        : gcd
PDK / Node         : ics55
...
[ 2. TIMING CLOSURE & PERFORMANCE ]
  Target Clock Period                  5.0 ns              Target freq: 200.0 MHz
  Setup Slack (WNS / TNS)              -0.25 ns / -1.2 ns  VIOLATION
...
[ 8. FLOW EXECUTION COST ]
  Stage              Tool                  Runtime     Peak Mem  State
  Synth              yosys                     18s          512MB  Success
```

说明：inspect/export 会先刷新各步 analysis（与 GUI 一致）；report 默认按现状抽取（可用引擎 API `generate_text_report(workspace, refresh_analysis=True)` 要求刷新）。报告不要求 flow 完成——跑到哪一步就总结到哪一步。

### 12.2 qor — QoR 总体计分报告

对当前 workspace 运行 ECC-QoR V5 引擎。它把三个问题分开：五个物理质量坐标（`timing`、`interconnect`、`area`、`power`、`robustness`）、阻断性和建议性可行性门禁，以及证据完整度。ECOS Studio 直接消费同一份带版本的 `home/qor_report.json`，不另维护计分表。

标量总分使用 `qor_profile` 选中的权重（缺省为 `balanced`），并且**只在可评估维度上重新归一化**。因此未声明功耗预算且没有基线参考时 `power` 为 null，不会压缩其余维度的分数。任一阻断性门禁失败都把总分置为 `0` / `FAIL`；门禁依赖的步骤未执行，或门禁证据损坏，则返回 `NOT_RATED`，不伪造分数。初始区间为 `GREEN >= 90`、`YELLOW >= 75`、`ORANGE >= 60`、`RED < 60`；弱维度或低覆盖率可降低最终等级（见 QoR 参考 §4）。文本报告默认写入 `<workspace>/signoff/<design>_qor_report.txt`。下面是精简的 `--plain` 输出示例：

```console
$ ecc report qor --project gcd --plain
report=qor path=.../signoff/gcd_qor_report.txt bytes=... design=gcd \
  overall_score=97.99 qor_status=GREEN gate_status=PASS \
  dimensions="[{\"dimension\": \"timing\", \"score\": 100.0, \"state\": \"OPPORTUNITY\", \"features\": ...}, ...]" \
  view="cat .../gcd_qor_report.txt" status=written
```

报告包含总分与 profile、五维分解、可行性门禁、证据状态、确定性诊断和按优先级排列的干预假设。公式、profile、阈值和 JSON 契约见 [ECC QoR 参考手册](ecc-qor-ref.cn.md)。

`ecc report qor --json` 是只读查询：首条记录包含完整分析 `[0].qor` 和 `status=ok`，不含 `path`。它不写文本报告，也不刷新 `home/qor_report.json`。加上 `--compare baseline` 可按工作区名称或路径选择基线，获取对比结论 `[0].compare_verdict` 和差异 `[0].delta`（当前值减基线值）。不加 `--json` 时，默认写入文本报告（含可选的对比结果）并刷新 `home/qor_report.json`。无论是否使用 `--json`，指定 `-o PATH` 时都只写指定的报告。

### 12.3 checklist — 签核清单报告

读取 `home/checklist.json`（schema v3 签核清单，由 flow 步骤/`ecc signoff inspect` 维护）渲染状态报告：总览（passed/blocked/attention/unavailable）、**BLOCKED 项明细**（含失败原因与 evidence 路径）、ATTENTION 项、全量表。清单不存在时返回 `checklist_unavailable`。默认写 `<workspace>/signoff/checklist_report.txt`。

每个设计步骤（从综合到 filler，以及 harden）都会检查它交给下一步的文件：综合检查映射网表（`artifact.synthesis.netlist`），布局布线各步骤检查输出的 DEF 与网表（`artifact.<step>.def`、`artifact.<step>.verilog`），harden 检查 GDS/LEF/LIB。文件缺失或为空会拦下该步骤的清单，因此失败或被取消的步骤会指出它没有产出的文件。

```bash
ecc signoff inspect --project gcd    # 先刷新 checklist（若还没有）
ecc report checklist --project gcd
```

### 12.4 step — 单步骤 feature / analysis / checklist 报告（只读预览）

按步骤查指标 ID、计算方法、单位及缺失条件，见 [逐步骤指标参考](ecc-step-metrics.cn.md)。

直接在终端预览**单个 step** 的三类产物，不写任何文件、不刷新任何快照（本命令不加载 Workspace，因此不会触发配置迁移或追加 workspace 日志）。它是 `ecc status` 的深挖对应物：`status` 回答"run 跑到哪了"，`report step` 回答"这一步到底发生了什么"：

- 不带参数：全部 step 概览表（状态、runtime、峰值内存、指标数、quality、checklist 状态）
- 带 `STEP`：该 step 的三节明细
  - `feature`：`feature/<Step>.step.json` 的 run facts（state/runtime/peak_memory/constraints）与工具 facts + `feature/<Step>.db.json` 的分组设计统计（Design Layout / Statis / Instances）
  - `analysis`：`analysis/qor_metrics.json` 全量指标（值/单位/类别/角色）+ `analysis/qor_summary.json` 的 quality 状态与 quality gates（如 `qor.drc.clean — drc_count=336 == 0`）
  - `checklist`：`<step>/checklist.json`（v3 契约，缺失时回退 `home/checklist.json` 按步骤过滤）
- `--section` 可重复指定，只输出选中的节；某节产物缺失时该节显示 `unavailable`

step token 与 `ecc log` 同源（`synthesis/pre_floorplan/macro_placement/post_floorplan/placement/cts/...`），同时接受 flow 内部名（如 `timing_optimization`）与目录名变体（`timing_optimization`）；未知 token 返回 `unknown_step` 并列出可用值。

```console
$ ecc report step --workspace default
[report step]
  workspace : /tmp/gcd/default
  steps     : 17

  step                   tool         status    runtime  peak MB  metrics quality  checklist
  synthesis              yosys        success   0:0:17   1165.89  10      pass     ready
  lec@synthesis          kepler_formal success   0:0:1    0.164    -       -        ready
  pre_floorplan          ecc          success   0:0:1    97.516   -       -        ready
  macro_placement        ecc          success   0:0:5    97.516   -       -        ready
  post_floorplan         ecc          success   0:0:1    97.516   11      pass     ready
  ...
  drc                    ecc          success   0:0:3    42.0     12      blocked  blocked (1 blocked)

$ ecc report step Synthesis
[report step]
  step      : synthesis (Synthesis)
  tool      : yosys
  status    : success
  runtime   : 0:0:17, peak 1165.89 MB
  workspace : /tmp/gcd/default

  feature:
    run.peak_memory_mb                           1165.89
    run.runtime_seconds                          17.233
    run.state                                    Success
    ...

$ ecc report step drc --section analysis
  analysis:
    quality: blocked  (12 metrics, 0 missing)
    ...
    [BLOCK] qor.drc.clean — drc_count=336 == 0
```

#### 查询单步输出（outputs）

使用已有命令显式查询 Engineering Snapshot 登记的 DEF 和 Verilog 输出：

```bash
ecc report step placement --workspace <workspace> --section outputs
ecc report step sta --workspace <workspace> --section outputs --json
```

默认报告仍只显示 feature、analysis、checklist，保持既有行为。
`outputs` 不执行工具、不迁移 snapshot、不刷新工作区，也不扫描目录。
索引缺失或损坏时返回 unavailable，不生成新的索引。

- `exists`、`bytes`：查询时检查工作区内部文件，不信任缓存的 exists。
- `availability`：available、missing 或 outside_workspace。外部引用不访问文件系统。
- `validity`：未成功的 step 为 not_current；成功也只标记 unknown，文件存在和
  step 成功不足以证明 hash、corner 或输入一致性。
- 本版本仅查询 snapshot 已登记的 DEF/Verilog，不承诺完整 GDS、日志或报告清单。

### 12.5 snapshot — 保存已有运行快照

```bash
mkdir -p comparisons
ecc report snapshot --project /path/to/project --workspace default -o comparisons/before.json
ecc run --project /path/to/project --workspace default --only placement
ecc report snapshot --project /path/to/project --workspace default -o comparisons/after.json --json
ecc compare run --baseline comparisons/before.json --current comparisons/after.json --json
```

#### 范围与选择器

复用 report 的 `--project`、`--workspace` 与共享工作区解析。项目只有一个活动
工作区时可省略 `--workspace`；多个工作区时必须显式选择。受管的外部工作区沿用
现有绝对路径选择器。错误 manifest 或未声明的工作区不会回退到其他工作区。

只读取已提交的 `home/engineering-snapshot.json`。不加载 Workspace、不迁移或
刷新快照、不修改配置和 flow、不执行 EDA、不扫描产物目录、不复制 artifact 内容。
运行中保存只代表读取时已提交的投影，不是对执行进程的冻结或最终结果保证。
建议 before 在修改或运行前保存，after 在期望的运行完成后保存。

#### 目标与安全性

- `--output/-o` 必填，相对路径基于进程当前目录，支持 `~`。
- 目标必须位于源工作区外，父目录必须已存在；父目录符号链接解析后仍检查范围。
- 拒绝所有已有目标，包括文件、目录、正常或悬空符号链接；首版没有覆盖选项。
- 不接受 `.gz` 目标，不压缩、不迁移 schema，保留已有字段与 revision。
- 读取和保存均遵守 16 MiB 上限；非法 JSON、非有限数、schema 或身份错误均失败。
- 同目录临时文件写完后通过 hard link 原子发布，不覆盖并发创建的目标。
  不支持 hard link 的文件系统返回写入失败，不使用非原子回退。
- 失败清理本命令临时文件；已有目标和工作区文件不被修改。
- 导出内容不保证与源文件字节一致，但 JSON 对象相同；artifact 路径仍是源工作区
  的引用，不是可迁移交付包，不证明 artifact 内容保持一致。

#### 输出契约

默认文本、`--plain`、`--json` 复用共享输出方式，不可同时使用后两者。
终端只输出保存元数据，快照正文写入指定文件。JSON 顶层为记录数组：

```json
[
  {
    "report": "snapshot",
    "path": "/path/to/comparisons/before.json",
    "source": "/path/to/project/default/home/engineering-snapshot.json",
    "bytes": 2048,
    "schema_version": 7,
    "workspace_id": "workspace-gcd",
    "workspace_revision": 1,
    "status": "written"
  }
]
```

`workspace_id` 是快照内部身份，不一定等于项目 manifest 的工作区名称。
示例路径和字节数仅作说明，实际值取自保存结果。

| 情况 | 错误记录 | 退出码 |
| --- | --- | --- |
| 成功保存 | `report=snapshot, status=written` | 0 |
| 缺失、损坏、超限或身份不一致的快照 | `snapshot_read_failed` | 1 |
| 工作区内目标、父目录无效、压缩目标 | `report_destination_invalid` | 1 |
| 已有目标或并发创建目标 | `report_destination_exists` | 1 |
| 保存文件的 I/O 错误 | `report_write_failed` | 1 |
| 工作区/项目选择错误 | 共享 manifest/workspace 错误 | 1 |
| 缺少 output 或互斥输出参数 | 参数校验错误 | 2 |

#### 实现边界

`engine.snapshot.store` 维护 bounded reader 和身份校验；`engine.snapshot.export` 维护
目标约束和不覆盖保存；`cli.command_handlers.report_snapshot` 映射结果与错误。
`report snapshot` 与 `compare run` 使用同一快照 schema，不新增持久化格式。

### 12.6 compare run — 比较两份运行快照

#### 范围与用法

```bash
ecc compare run --baseline before.json --current after.json
ecc compare run --baseline before.json --current after.json --plain
ecc compare run --baseline before.json --current after.json --json
```

两参数均为必需的、未压缩的 Engineering Snapshot JSON 文件路径，支持相对路径和
`~`。不接受 run ID、workspace 名称或目录，不需要 `--project` / `--workspace`。
现有 `ecc run` 执行入口不变。

当前 snapshot 是 workspace 的已提交投影，不是历史运行数据库。运行前后必须分别
保存一份快照；CLI 不自动记录历史，不重建旧结果，也不读取 artifact 内容。

```bash
mkdir -p comparisons
ecc report snapshot --workspace /path/to/workspace --output comparisons/before.json
ecc param set placement:place.target_density 0.30 --workspace /path/to/workspace
ecc run --workspace /path/to/workspace --resume
ecc report snapshot --workspace /path/to/workspace --output comparisons/after.json
ecc compare run --baseline comparisons/before.json --current comparisons/after.json --json
```

保存 before 时先确保 workspace 已停止运行；after 建议在流程完成后保存。仅重跑单步
可能使后续步骤失效，从而缺少最终 QoR；这时返回 unknown/unavailable 是正确结果。

`report snapshot` 只保存已有快照，不刷新结果；目标必须位于源工作区外，父目录必须
已存在，且目标不能已存在。保存时会校验快照；它不自动等待运行结束，也不复制
artifact 文件。详见本指南 §12.5。

#### JSON 契约

复用 ECC 公共输出契约，顶层是记录数组，首条记录为：

```json
[
  {
    "record": "run_comparison",
    "status": "success",
    "schema_version": 1,
    "baseline": {
      "workspace_id": "workspace-gcd",
      "workspace_revision": 1,
      "schema_version": 7,
      "source": "before.json"
    },
    "current": {
      "workspace_id": "workspace-gcd",
      "workspace_revision": 2,
      "schema_version": 7,
      "source": "after.json"
    },
    "summary": {
      "overall": "improved",
      "scope": "numeric_metrics_and_qor_score_only",
      "counts": {"improved": 1, "regressed": 0, "unchanged": 0, "unknown": 0}
    }
  }
]
```

示例省略了以下完整结果字段：

| 字段 | 含义 |
| --- | --- |
| `compatibility` | 保存的上下文元数据是否可比，以及不可比原因 |
| `steps` | 以 name/tool 对齐的前后 flow 记录，包含状态和已保存的 runtime 等字段 |
| `metrics` | 以 id/scope/corner/analysis_group 对齐，含前后值、单位、delta、trend、reasons |
| `qor` | 已保存的 score、各维度数值比较，以及 feasibility/evidence/power 等字段变更 |
| `parameter_changes` | 顶层参数的 added/removed/changed；保留 null 与缺失的区别 |
| `configuration_changes` | 已保存的 workspaceSpec/workspaceBindings 变更，不代表完整版本锁 |
| `signoff` / `checklist` | 前后已保存的原始投影与 change，不实时生成签核报告 |
| `artifacts` | 按相对 reference 对齐的索引变更，忽略路径身份 artifactId 的差异 |
| `warnings` | 内容未验证、总体数值趋势不等于签核结论等限制 |

文本默认显示摘要和 metric 趋势；`--json` 提供完整结构。`--plain` 使用公共 key=value
格式，复杂字段遵循既有 plain 表示；自动化解析嵌套字段请用 `--json`。

#### 比较与判定规则

- delta = current - baseline；缺失、非数值或布尔值不补零，delta 为 null。
- 单位优先读记录的 unit；现有记录未声明 unit 时复用 QoR metric registry 的单位。
  单位缺失、不一致或偏离规范单位时不计算 delta，不自动换算。
- 仅 registry 已定义方向的指标可判断 improved/regressed。未知指标、trend_only 和
  target_range 只提供可用的 delta，trend 为 unknown，不虚构阈值。
- flow 定义/顺序、design/inputs/PDK 元数据、约束参数或 corner context 等变化会
  禁用相关趋势判断。不同 workspace 可以展示差异，但首版不做跨 workspace 优劣判断。
- 优化参数变更会被列出，不会仅因 target_density 改变而禁用所有指标比较。
- QoR score 只有相同 schema/engine/profile 且两侧 available 才可判断；维度还要求
  featureIds 一致、不是 UNKNOWN。QoR 没有保存时明确 unavailable。
- summary 只汇总 metric 与 QoR score 趋势，不包含 flow/checklist/signoff 的质量判断。
  有未知项或没有可评估项时为 unknown；有改善和退化时为 mixed，否则为
  improved/regressed/unchanged。各项 counts 仍保留已识别的部分趋势。两侧都没有数值
  score 时，该项不参与汇总，不可用状态单独保留在 qor；summary 不代表完整 QoR。
- artifactId 是路径身份，不是内容 hash。所有 artifact 的 content_comparison 都是
  unknown；索引 unchanged 绝不意味着文件内容相同，也不重新读取当前文件伪造历史 hash。
- 保存的元数据一致不证明 RTL/PDK/SDC 内容一致；不作为 tapeout 判定或阈值 gate。

#### 校验与错误矩阵

支持当前 runtime 已支持的 snapshot schema，不迁移输入。单文件上限使用现有
`ENGINEERING_SNAPSHOT_MAX_BYTES`（16 MiB）。保存文件读取复用 snapshot schema 和路径
校验，但不使用文件旁边的 workspace command metadata 重新绑定历史身份。

| 情况 | 结果 | 退出码 |
| --- | --- | --- |
| 完成比较，包括 regressed/mixed/unknown | `run_comparison`，status=success | 0 |
| 缺少参数或同时使用 --plain/--json | 公共 CLI 参数错误 | 2 |
| 缺失、不可读、非法 JSON、超限、压缩输入、非有限数或非法 schema | `snapshot_read_failed`，含 role/path/reason | 1 |
| 非法 metric/step 投影、重复比较键 | `snapshot_compare_failed`，含 reason | 1 |

同文件比较合法。有有效 metric 时得到 unchanged；完全无数据时不能声称质量未变，
summary 为 unknown。对两侧文件不加锁，不支持可靠比较正在写入的文件。

#### 开发接口与测试点

```python
read_engineering_snapshot_file(path: str | Path) -> dict[str, Any]
compare_snapshots(baseline: dict, current: dict) -> dict
```

文件读取归 engine/snapshot/store 所有，纯比较归 engine/snapshot/compare 所有。CLI 使用
独立 typed input、command handler、shared create_app/execute_command 和渲染注册。
不加载 workspace、不执行 EngineFlow、不生成报告、不创建目录或锁。

测试覆盖：三种输出、输入大小/编码/schema/路径、重复键、正负数/零/缺失/布尔/非有限数、
单位与分析上下文、QoR profile、同文件、回归退出码、artifact 身份语义和只读性。

错误：以相同 artifactId 推断 GDS 内容相同；把缺失 WNS 当 0。
正确：内容比较标 unknown；缺失值保留 null 并给出 value_unavailable。

### 12.7 project — 项目工作区 QoR / step / checker 矩阵

```bash
ecc report project --project /path/to/project
ecc report project --project /path/to/project --json
ecc report project --project /path/to/project --plain
```

在项目根目录或其受管工作区根目录可省略 --project。显式 --workspace 不用于此
项目级报告。首版无 --output，终端输出可通过 shell 重定向保存。

#### 矩阵与排序

读取清单中全部工作区，包括 archived 和合法外部工作区，不扫描无关项目子目录。
每行包含 workspace、QoR 分数、flow 总状态、清单状态，以及 step/tool 状态列。
工作区当前状态看 **Status**（`status`），与 `ecc workspace list` 一致。
**Flow**（`flow_status`）显示流程账本的聚合状态。
**Manifest**（`manifest_status`）显示 `project.json` 中为兼容旧版保留的登记状态。
运行过程不会更新这个字段，因此流程结束后它仍可能显示 `not_started`。

列集按清单与各 flow 的已有顺序取并集，与 QoR 排序后的行顺序无关；不声称
不同 flow 存在统一执行拓扑。相同步骤使用不同 tool 时是不同列。

- 有效 QoR 分数降序，真实 0 分保留，相同分数维持清单顺序。
- 缺失、损坏、NOT_RATED、身份不匹配或陈旧分数为 null，排在末尾，rank=null。
- QoR 使用既有 home/qor_report.json 与 QoR v3 校验，不创建另一套评分算法。
- QoR flow_steps 必须匹配当前 flow 状态；运行中的记录带 provisional=true。
- flow 总状态与进程登记、manifest_status 分开。局部重跑可能为 partial，
  checker 运行 success 不意味着无违例。
- 确定不在该 flow 的步骤显示 N/A；flow 无法读取时，缺失列显示 unknown。
- 不同评分 profile 会警告不可直接比较；排序不是签核、tapeout 或最佳设计结论。

#### checker 证据

分类复用 flow category 与 canonical FlowStepCategory，不根据工具名称猜测。
只有当前成功步骤的匹配证据才可读取 count；未启动、运行中、失效或失败步骤，
即使旧文件还在，也不得显示当前 clean 或零违例。

| Checker | 显示依据 | 数量语义 |
| --- | --- | --- |
| DRC | schema-v3 metrics 的 drc_count | 单个明确非负整数 count |
| LVS | schema-v3 metrics 的 lvs_count | 单个明确非负整数 count |
| STA | setup/hold violation count | 分项保留，不跨 corner 相加，不给混合总数 |
| post_route_lec | `report project` 只展示 result.json 中已保存的 proven 状态 | `proven_saved`；数量和当前 `has_violations` 均为 null。用 `signoff check --profile physical_signoff` 重新核验网表内容 |
| rcx / power_analysis / 自定义 checker | 执行状态 | 无通用违例计数则 not_applicable，count=null |

计数必须与 step/tool、success 状态和 count 单位匹配；布尔、负数、分数、非有限数、
重复/缺失候选或明确无效的 metric selector 不会变成零。STA 缺少一项时，已知非零
项可证明存在违例；只有全部要求项都为零才能标 clean，不伪造缺失数量。

不把 failed checklist 条目数、WNS/TNS、corner 数量、missing corner 数或执行失败
解释成物理违例数量。文件为已保存事实，状态匹配不证明内容指纹或全局签核完整性。

#### JSON / plain 契约

JSON 顶层沿用记录数组。真实首条记录示例（节选，`columns`/`workspaces` 数组按 flow 顺序展开）：

```json
[
  {
    "report": "project",
    "schema_version": 1,
    "project": "/path/to/project",
    "design": "gcd",
    "status": "partial",
    "sort": "qor_score_descending_missing_last_manifest_order_ties",
    "columns": [
      {"step": "synthesis", "token": "synthesis", "tool": "yosys"},
      {"step": "pre_floorplan", "token": "pre_floorplan", "tool": "ecc"}
    ],
    "warnings": []
  }
]
```

字段说明：

```text
report=project
schema_version=1
project, design, status, sort
columns=[{step, token, tool}, ...]
workspaces=[{workspace_id, workspace, status, archived, flow_state, run_state, runtime?, manifest_status, flow_status, rank, qor, steps}, ...]
warnings=[...]
```

qor 包含 score、availability、scalar_status、profile、scoring_engine、source 与
provisional。每个 step 包含 step、tool、state、category 与 checker（普通步骤为 null）。
checker 包含 availability、verdict、has_violations、violation_count、counts、source。
counts 按 canonical metric ID 分项保存。null 与真实 0/false 必须区分。

plain 使用现有严格行记录序列化：project_report、step_column、workspace、
workspace_step、checker_count、warning。关联以 workspace_id 与 step/tool 为键，
不把嵌套 Python dict 转成字符串。不允许同时使用 --plain 与 --json。

#### 错误、不变性与限制

合法空项目返回空矩阵、status=available、退出码 0。工作区局部缺失保留原行并
标注原因，整体 status=partial，退出码仍为 0；不是所有工作区签核通过的保证。
项目配置错误、坏/缺失 manifest 返回 1；参数错误返回 2。

读取 flow/QoR 使用现有 16 MiB 上限，checker 小报告使用 1 MiB 上限。解析错误、
过度嵌套和越界 symlink 路径按不可用处理，不读取工作区外的证据内容。
不加载或迁移 Workspace、不启动 EDA、不刷新评分或快照、不写入任何报告文件。
项目正在运行时并不锁定所有工作区，不承诺跨文件/工作区原子视图；可在运行结束
后重新查询。要生成或保存单工作区结果，继续使用已有 run/report/snapshot 命令。

### 12.8 tuning — 项目调优

```bash
ecc report tuning --project "$PROJECT" --workspace "$WORKSPACE" --compare "$BASELINE" \
  --objective active_std_cell_area --objective sta_setup_wns --json
```

使用同一项目中登记的工作区 ID。默认文本和 `--plain` 展示 PPA 实测、调参依据和资源估算。兼容别名 `ecc report quality` 使用相同参数和输出格式。`--json` 的 `[0].quality.tuning` 给出下一步动作和理由，`selection` 至多提供一个待预览的参数变化。没有该字段的旧报告只能用作参考。
`--set` 仅做预览。命令不启动 EDA 或应用参数。先用 `ecc param show KEY --project "$PROJECT" --workspace "$WORKSPACE" --json` 核对 `support` 与 `firstAffected`。`parameters.preview.valid=true` 只表示输入合法。若 `tuning.selection=null`，应停止沿用上次建议。
复验时从准备派生的工作区重新预览，以 `parameters.preview.firstAffected` 为起点创建独立候选。需要核对工具和工艺身份时，在基线和候选启动前都设置 `ECC_TUNING_VERIFY_INPUTS=1`。评分见 `ecc report qor`，签核仍使用 `ecc signoff`。
`--objective METRIC` 最多指定三个目标，`--constraint` 最多指定 16 个含 `metric`、`operator`、`value`、`unit` 的 JSON 对象，`--set KEY=VALUE` 最多预览 16 个不同参数。
`--history-limit` 指定其他工作区数量（1–64，默认 16）。仅 `--refresh-index` 或 `--clear-index` 会修改本地索引。集成端可传隐藏选项 `--expected-revision N`，过期预览会返回 `QUALITY_STALE`（退出码 1）。比较规则和采样限制见[项目调优](project-tuning.md)，可离线运行 `ecc doc tuning --lang cn`。

## 13. gdsview — 在 KLayout 中打开 GDS

```bash
ecc gdsview --project <project> --workspace <workspace> --step <step>
```

命令会在指定 step 的 `output` 目录中查找唯一的 `*.gds` 或 `*.gds.gz` 文件，
使用 KLayout 的交互式 `LayoutView` 打开，自动展开层次并保持窗口直到用户关闭。
命令不会生成 PNG。

命令启动 KLayout GUI 可执行文件并传入选中的 GDS，不会为 ECC CLI 额外引入
PyQt/PySide，也不会改变 ECOS Studio AppImage 的打包内容。Qt 运行时由
KLayout 自己提供；可执行文件只在执行 `gdsview` 时查找。

并不是每个 flow step 都会生成 GDS。若指定 step 没有 GDS，命令返回
`gds_view_unavailable` 并列出当前 workspace 中有 GDS 的步骤；若存在多个 GDS，
返回 `gds_view_ambiguous` 并列出候选路径。缺少 KLayout GUI 可执行文件或
Linux 图形环境时，也会返回独立的诊断，不会静默切换到其他步骤。

```bash
ecc gdsview --workspace default --step harden
```

## 13.5. defview — 从 DEF 生成几何数据

```bash
ecc defview --def layout.def.gz --workspace baseline --json
```

用 `--def` 指定 `.def` 或 `.def.gz` 文件。ECC 使用所选工作区的 LEF 和参数，
将几何数据写入 `<workspace>/defview/`。成功时，JSON 记录的 `geometry`、
`geometry_manifest` 和 `log` 分别给出几何数据、几何清单和日志的路径。

## 13.6. edit — 查看或编辑版图布线

先运行 `ecc edit inspect --workspace NAME --step routing`。`--step` 可选已完成的 `post_floorplan`、`routing` 或 `filler`。
用 `show` 查看编辑历史，`verify FILE` 校验 JSON 补丁，`apply FILE` 应用补丁（`-` 从标准输入读取）。
`ecc edit pdn` 操作电源与地线，`ecc edit net` 操作普通网络。两组命令都能增删、移动走线或过孔，调整线宽和设置状态。
用 `export --output FILE` 导出编辑结果，`reset` 清空编辑。更改默认提交到步骤输出，可用 `--no-commit-step-output` 关闭。

## 14. chipview — 打开保存的 geometry 版图

```bash
ecc chipview --project <project> --workspace <workspace> --step <step>
```

该命令打开与 ECOS Studio 点击版图缩略图相同的原生 Chip Viewer。命令读取
`<step>/output/geometry/geometry.manifest` 及其 sidecar 文件，不读取 GDS，
也不生成 PNG。请从 ECOS Studio AppImage 的内置终端运行，以便
`ECOS_CHIP_VIEWER_BIN` 指向 AppImage 内的 `chip-viewer-native`；开发环境也
可以通过该变量显式指定可执行文件。

命令启动前会检查项目、workspace、flow step、geometry manifest、Viewer
可执行文件和 Linux 图形环境。缺少任一条件时会返回明确的错误原因、期望路径
和修复建议。Viewer 的 stdout/stderr 保存在
`<workspace>/.chip-viewer/logs/`。

命令支持 `--plain`（输出稳定的 `key=value` 记录）和 `--json`（输出 JSON
记录数组）。成功记录包含 `status=started`、step、manifest 路径、Viewer
路径、Viewer PID 以及日志路径。workspace/geometry、Viewer、显示环境或
Viewer 启动失败时返回退出码 `1`，常见错误码包括
`chipview_step_not_found`、`chipview_geometry_invalid`、
`chipview_viewer_unavailable`、`chipview_display_unavailable` 和
`chipview_launch_failed`。

AppImage 不作为 GDS 输入解析。命令只要求 AppImage 内的
`chip-viewer-native` 可被发现：ECOS Studio 内置终端会注入
`ECOS_CHIP_VIEWER_BIN`，也可以使用
`ECOS_ELECTRON_RESOURCES_PATH/binaries/chip-viewer-native` 或 PATH。若找不到
可执行 Viewer，请从 AppImage 内置终端运行，或显式设置
`ECOS_CHIP_VIEWER_BIN`；命令不会回退到 `gdsview`。

只有 geometry snapshot 集合中的步骤会发布该 manifest（例如
`pre_floorplan`、`macro_placement`、`post_floorplan`、`placement`、
`diff_sizing`、`cts`、`timing_optimization`、`legalization`、`routing`、
`filler`、`lvs`、`drc`、`rcx` 和 `sta`）。Harden 不发布 geometry snapshot，
因此打开 Chip Viewer 时应选择会生成快照的步骤：

```bash
ecc chipview --workspace default --step filler
```

## 14.5 fe — RTL 前端

ECC-FE 在设计进入 RTL-to-GDS 流程之前检查它（review、elaboration、lint，
CPU 设计还有仿真）。它是独立的程序 `ecc-fe`，单独安装和发布。`ecc fe`
用来运行它：

```bash
ecc fe init my_core --kind rtl --top core --filelist rtl/core.f
ecc fe run --project my_core
ecc fe status --project my_core
ecc fe --help
```

`fe` 之后的所有参数（包括 `--help`）原样交给 `ecc-fe`，它的输出和退出码
也原样返回。ECC 不了解 ECC-FE 的子命令；具体用法见 `ecc fe --help` 和
ECC-FE 的文档。经 `ecc fe` 运行时，ECC-FE 在输出中自称 `ecc fe`，所以它
提示的后续命令可以照原样输入。

查找 `ecc-fe` 的方式与其他外部工具相同：设置了 `CHIPCOMPILER_ECC_FE_ROOT`
（指向 ECC-FE 的安装目录，发布包或源码检出均可）时，使用其下的
`bin/ecc-fe`；否则从 `PATH` 中查找。两处都找不到时 `ecc fe` 以退出码 127
结束。

两个工具只在一处衔接：`ecc-fe handoff` 为通过前端的设计写出交接清单，
`ecc rtl import --from-fe` 导入它（§8.5）：

```bash
ecc fe handoff --project my_core
ecc rtl import --from-fe my_core/handoff/default --project /projects/chip
```

## 15. 端到端典型工作流

```bash
ecc init gcd && cd gcd
# 放入 RTL，编辑 ecc.toml（top/clock/frequency、pdk.root、flow.preset）——
# 也可以不打开编辑器，直接用命令声明：
ecc project set design.top gcd && ecc project add design.rtl rtl/gcd.v
ecc pdk set-root ~/pdk/icsprout55-pdk   # （可选）手动下载的 PDK 用这条接入
ecc doctor                         # 环境体检（PDK/yosys/slang/组件）
ecc check                          # 项目配置校验通过再运行
ecc run --preset rtl2gds           # 一次性跑完整链（synthesis→…→harden）
ecc run                            # 再跑一次：已成功 → no_op；中断/失败 → 自动续跑
ecc status                         # 看步骤状态；失败时：
ecc log placement                  # 看出错步骤日志（TEXT 模式自动高亮错误行）
ecc param set placement:place.target_density 0.55   # 调参数后重跑
ecc run --overwrite --preset rtl2gds
ecc param set placement:place.target_density 0.65 --workspace default   # 或只局部调一个 workspace 的参数，不动 ecc.toml
ecc run --workspace default        # 从失效步骤继续跑
ecc run --workspace default --only placement --force   # 或原地单步复跑（已成功需 --force）
ecc run --workspace default --from cts --to routing  # 或原地重跑一段
ecc workspace refresh default      # ecc.toml 的输入/PDK/preset 变了，重建 workspace 但不执行
ecc config placement                   # 查看该步实际生效的配置文件
ecc signoff inspect                # 签核就绪度（blocked 也 rc=0）
ecc signoff export -o gcd_signoff.tar.gz    # 就绪后导出签核包
ecc report summary                 # 生成文本设计总结（signoff/<design>_design_summary.txt）
ecc report qor                     # QoR 总分报告（signoff/<design>_qor_report.txt）
ecc report checklist               # 签核清单报告（signoff/checklist_report.txt）
ecc report step drc                # 终端预览单步骤 feature/analysis/checklist（只读）
ecc gdsview --workspace default --step harden
ecc chipview --workspace default --step filler
```

创建多个受管 workspace 做对比实验（每个独立目录、互不干扰）：

```bash
# `--workspace` 在创建前自动登记到 project.json。
ecc init gcd && cd gcd
ecc run --workspace baseline --preset rtl2gds                 # 基线：默认参数
ecc run --workspace exp1 --preset rtl2gds --set placement:place.target_density=0.65
ecc status --workspace exp1
ecc log --workspace exp1
ecc report qor --workspace baseline    # 两个 run 的 QoR 报告分别对比
ecc report qor --workspace exp1 --compare baseline

# 已有现成综合网表时，也可以从中间步骤起建范围 workspace（入口输入要求见 §5.1）：
ecc run --workspace pnr --from prefloorplan --to routing
```

含硬宏的设计可改用手工摆放（完整说明见 §9.5）：

```bash
ecc macro set u_ram0 --x 10 --y 20.5 --orient R0 --workspace default
ecc run --workspace default   # 从 macro_placement 续跑：跳过自动宏摆放，按手工位置提交宏
ecc macro show --workspace default
```

`project.json` 生成后，项目级查看、签核和报告命令按已声明的 workspace 选择；只有一个活跃 workspace 时自动选中，多个活跃 workspace 时必须显式传 `--workspace NAME`（否则报 `workspace_required` 并列出可用名称）。不再使用的 workspace 可在 `project.json` 中把其 `status` 改为 `archived`，使其退出自动选择。

## 16. 自动化使用与安全边界

本节面向自动化代理（agent）、脚本和批量实验补充操作约束，前文的命令契约仍然有效。

### 16.1 公开边界与状态判定

- 项目、workspace、参数、宏、PDK、运行、报告和签核状态，一律只通过公开的 `ecc` CLI 修改。
- 不要绕过 CLI 直接编辑 `ecc.toml`、`project.json`、`home/params.toml`、`home/flow.json`、受管的 JSON/Tcl、分析报告或 checklist。
- CLI 尚未暴露的字段，如实报告能力缺口（capability gap）即可；不要编造命令，也不要强行写内部文件。`--plain` 输出要按重复的 `key=value` 记录来解析——它不是 JSON，也不要对它用 `eval` 或 `source`。
- CLI 执行成功、请求的 flow 完成、QoR/签核门禁通过、导出物可复现，这四件事要分开报告。缺失的数据不是零；ECC 的 export-ready 也不等于代工厂的 tapeout 认证。

### 16.2 实验、恢复与诊断

默认串行执行，同一个 workspace 不要并发地运行、调参、刷新或导出。每个新候选都用新 workspace，并记录输入、PDK/库、工具版本、参数覆盖（override）、seed、线程数、设备、资源预算和原始报告。恢复运行前先查看 `status`、`log` 和 ledger，优先用 `--resume` 或按精确范围重跑；不要未经确认就 `--overwrite`、删目录或杀掉无关进程。失败时保留第一个错误及其上下文，然后按顺序排查：版本、项目声明、workspace 注册、`doctor`、PDK/库文件、入口输入、失败步骤的日志。不要靠放宽约束、降低频率、删除 corner 或跳过验证来"制造成功"。
### 16.3 自动化契约：退出码与打包 smoke

`ecc signoff check` 即使门禁不通过也会输出完整 JSON 记录。自动化脚本应同时检查
汇总记录和进程退出码：`0` 表示通过；`6` 表示必需门禁失败，包括 `physical_signoff`
下的 `lec_stale`；`7` 表示没有必需门禁失败，但至少一项为 `unknown`（例如证明缺失或
无法唯一定位）。参数错误仍为 `2`；已有 workspace/process 退出码（`20`–`23`）
保持不变。

可以使用真实项目验证打包后的可执行文件，不需要导入源码树：

```bash
python packaging/cli_smoke.py \
  --binary dist/ecc \
  --project /path/to/gcd \
  --workspace default
```

smoke runner 会依次检查 `status`、`report step`、`report project`、`signoff check` 和
`pdk verify`，要求每个命令输出非空 JSON 记录数组，并保留质量门禁的非零退出码供 CI 汇报。
