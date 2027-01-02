# ECOS Chip Compiler (ECC)

<div align="center">

**开源芯片设计自动化解决方案**

[![ECC](https://img.shields.io/badge/ECC-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc)
[![ECC-PlaceOpt](https://img.shields.io/badge/ECC--PlaceOpt-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc-placeopt)
[![ECC-Tools](https://img.shields.io/badge/ECCTools-EF6C00?style=for-the-badge)](https://github.com/openecos-projects/ecc-tools)
[![Release](https://img.shields.io/github/v/release/openecos-projects/ecc?include_prereleases&style=for-the-badge)](https://github.com/openecos-projects/ecc/releases/latest)
[![License](https://img.shields.io/badge/License-Apache_2.0-121011?style=for-the-badge&logo=apache&logoColor=white)](LICENSE)

[![Python](https://img.shields.io/badge/Python-121011?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Nix](https://img.shields.io/badge/Nix-121011?style=for-the-badge&logo=nixos&logoColor=white)](https://nixos.org/)

[![documentation](https://img.shields.io/badge/documentation-121011?style=for-the-badge)](README.md)
[![文档](https://img.shields.io/badge/文档-121011?style=for-the-badge)](README.cn.md)

</div>


## 项目简介

ECOS Chip Compiler 是一个**开源芯片设计自动化解决方案**，集成 EDA 工具（Yosys、[**ECC-PlaceOpt**](https://github.com/openecos-projects/ecc-placeopt)、[**ECC-Tools**](https://github.com/openecos-projects/ecc-tools)、KLayout）实现完整的 17 步 RTL-to-GDS 设计流程（`v0.2.0-alpha.2.post1`）。由 [**ECOS 团队**](https://github.com/openecos-projects) 开发维护。

GUI（ECOS Studio）已迁移至 [ecos-studio](https://github.com/openecos-projects/ecos-studio) 仓库。

**使用方式：**
- **CLI (`ecc`)** - 面向项目的命令行流程执行
- **Python API** - 将 `chipcompiler` 作为库使用


## 安装

### 快速安装（Linux x86_64，`v0.2.0-alpha.2.post1`）

通过 Cloudflare R2（<https://release.openecos.com>）一键安装已签名的 Alpha 版本（`v0.2.0-alpha.2.post1`）：

```bash
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | bash
```

脚本会自动引导 [ecosup](https://github.com/openecos-projects/ecos-installer) 并安装
ECC（`v0.2.0-alpha.2.post1`）、ECC-PlaceOpt、Yosys、Kepler Formal 和 ICS55 v2（9T）
`standard` 档 PDK（支持 CNB、GitHub Releases 与 Cloudflare R2 自动路由与回退）。
发布制品与校验和见 [Releases](https://github.com/openecos-projects/ecc/releases/latest)。

### 安装已签名的 9T 快照

如需显式锁定快照摘要或使用私有镜像，以下命令适用于 Linux x86_64（glibc ≥ 2.34、fontconfig、libxcb）。使用已通过独立可信渠道核验
发行版和根公钥的 [ecosup](https://github.com/openecos-projects/ecos-installer)。
先向发行方确认可用的签名 9T 快照、完整 SHA-256 和对应的 ECC 提交号。
如果还没有可信客户端或匹配的快照，请使用下文的源码构建方法。
旧的公开引导脚本可能安装不兼容的 PDK。

先查看解析计划。标准档包含 ECC、ECC-PlaceOpt、Yosys、Kepler Formal 和 ICS55 v2（9T），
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

默认渠道为 `alpha`。如需指定 Nightly 版本，在 `resolve` 和 `install` 中都加上
`--channel nightly --version TAG`，
标签取自已签名的渠道历史。[开发指南](docs/development.md#kepler-formal-lec-engine) 记录了 Kepler 和 KLayout 的许可审计。

### ICS55 9T 分档

ICS55 仅支持主线 v2（9T）。各 NLDM 档位共享 `ics55-v2` 基础包、LEF、RCX 和 4 组 GDS（3 个标准单元文件与 2 个 IO 文件）。
每个角均覆盖 HVT、LVT、SVT。

| 档位 | 覆盖范围 | 增量补装 |
|---|---|---|
| `lite` | MAX、TYP、MIN，共 9 个库 | `ecosup pdk add lite` |
| `standard`（默认） | 在 lite 上增加 WCL、ML，共 15 个库 | `ecosup pdk add standard` |
| `full` | 全部 16 个 NLDM 角，共 48 个库 | 标准档用 `ecosup pdk add extra`，也可用 `ecosup pdk add full` |
| `ccs` | 任一档可叠加的 9 个电流源模型包 | `ecosup pdk add ccs` |

```sh
ecosup pdk status
ecc pdk verify --profile standard --json
ecc pdk verify --root /path/to/icsprout55-pdk --profile auto --json
ecc doctor
ecc version --json
ecc check-update
```

`ecc pdk verify` 默认要求标准档，可指定 `lite`、`standard` 或 `full`。
`auto` 至少要求 lite，返回最高完整档位。上游 v2 的 7 个补充包对应 full 档。CCS 单独检测。
失败时在 JSON 最后一条记录中查看 `missing_files`、`missing_pdk_tier` 和 `install_hint`。

`ecc version --json` 返回构建身份、协议版本、PDK 档位和 PDK 模式版本，`ecc --version` 保留单行输出。
`ecc check-update` 默认读取 Nightly 静态索引，可用 `ECC_UPDATE_CHANNEL_URL`
指定 Alpha 或 Nightly 索引，多个镜像用逗号分隔。离线时设置 `ECC_OFFLINE=1`。

### Nix

已安装 [Nix](https://nixos.org/) 时，**带子模块**克隆仓库（必须——
`chipcompiler/thirdparty/` 会拉取 `ecc-tools` 和 `ecc-placeopt`），
然后通过 flake 运行 ECC：

```bash
git clone --recursive https://github.com/openecos-projects/ecc.git
cd ecc
nix run . -- --help
```

如果克隆时没带 `--recursive`：

```bash
git submodule update --init --recursive
```

### 源码构建

使用 `uv` 进行 Python 开发时，按上述方式（带 `--recursive`）克隆仓库，
然后配置工作区（源码开发的推荐方式）：

```bash
uv sync --no-build-isolation-package ecc-tools-bin --verbose
```

`ecc-placeopt` 作为独立二进制运行：可通过 `ecosup` 安装、使用 `nix build .#ecc-placeopt`
构建，或将 `CHIPCOMPILER_ECC_PLACEOPT_ROOT` 指向包含 `bin/ecc-placeopt` 的本地目录。
完整搭建见 [开发指南](docs/development.cn.md)。

如需自己编译可安装的 CLI 包（与官方 release 相同的 PyInstaller 流程）：

```bash
ECOS_PYINSTALLER_MODE=onedir uv run --no-sync --managed-python \
  pyinstaller ecc.spec --clean --noconfirm
# 重建 dist/ecc/（onedir；配合通过 ecosup 或 CHIPCOMPILER_ECC_PLACEOPT_ROOT 提供的独立 ecc-placeopt 使用）

# 先检查新构建的提交号和协议。
dist/ecc/ecc version --json
```

核对上文列出的协议字段。未写入构建信息的本地包可能显示 `commit` 为 `unknown`，
此时使用 `git rev-parse HEAD` 核对本地源码提交。保持打包目录完整，在仓库根目录的新终端中运行
`export PATH="$PWD/dist/ecc:$PATH"` 选择本地构建。
按[教程第 2.3 节](docs/guides/ecc-tutorial.cn.md) 配置 PDK 和后端工具。

```bash
ecc doctor
```

## 快速开始

以下命令使用已安装的 `ecc`。未安装时，在每条命令前加 `nix run . --`
（例如 `nix run . -- init gcd --example gcd`）。

ecosup 默认后端会配置 Yosys 和 ICS55 PDK。Nix flake 自带 Yosys，外部 PDK 可通过 `pdk.root` 指定。

使用内置 GCD 示例创建项目。命令会写入 RTL 并登记源文件。

```bash
ecc init gcd --example gcd
```

`ecc init` 生成的 `gcd/ecc.toml` 会将 `pdk.root` 留空。留空时 CLI 依次读取
`ECC_PDK_ROOT` 和 `CHIPCOMPILER_ICS55_PDK_ROOT`，使用首个非空变量。
ecosup 默认后端会设置 `ECC_PDK_ROOT`。也可以运行
`ecc pdk set-root /path/to/icsprout55-pdk --project gcd` 固定该项目使用的 PDK 路径。

```toml
[design]
name = "gcd"
top = "gcd"
rtl = ["rtl/gcd.v"]
clock_port = "clk"
frequency_mhz = 100.0
sdc = "timing_constraints_template.tcl"

[pdk]
name = "ics55"
root = "" # 使用受管环境，或在这里填写外部 PDK 目录

[flow]
preset = "rtl2gds" # rtl2gds | syn_sta | synthesis_lec
```

然后校验并运行：

```bash
ecc param set emir.technology_file_path /path/to/process.tech --project gcd
ecc check --project gcd
ecc run --project gcd
ecc status --project gcd
ecc log --project gcd
```

默认情况下，具名 workspace 创建在 `<project>/<workspace-id>`。如需在项目外部的
精确目录创建或选择 workspace，请把绝对路径直接作为 `--workspace` 选择器：

```bash
ecc run --project gcd --workspace /data/ecc/gcd/experiment
ecc workspace import recovered --project gcd --path /archive/ecc/gcd/recovered
ecc run --project gcd --workspace recovered --resume
```

对 `ecc run` 而言，单段字符串是 workspace 名称，继续使用项目内目录；绝对路径
是项目外 workspace 路径。新路径默认以目录 basename 作为 workspace ID；如果路径已经
登记，则沿用清单中的 ID。规范路径会登记到 `project.json`，后续可按登记的 ID 选择。

## CLI 命令

运行 `ecc --help`（或 `ecc <command> --help`）查看完整用法。常用命令：

旧版 `runs/` 项目与旧 workspace 格式不再迁移，请使用当前 ECC 新建项目和 workspace。

| 命令 | 说明 |
| --- | --- |
| `ecc init <name>` | 创建项目骨架和 `ecc.toml` |
| `ecc check` | 校验 RTL、约束、PDK、工具和配置 |
| `ecc doctor` | 检查主机环境：PDK、yosys（含 slang）和内置工具 |
| `ecc doc <topic>` | 在终端阅读内置文档（`config` 配置参考、`ug` 用户指南、`tutorial` 教程、`tuning` 项目调优） |
| `ecc rtl import` | 导入 RTL、filelist 或前端交接文件 |
| `ecc capabilities` | 列出已发现的工具适配器与流程 |
| `ecc area-estimate` | 用 Yosys 估算映射后的标准单元面积 |
| `ecc timing-estimate` | 测量映射面积和零线负载综合后时序 |
| `ecc run` | 运行配置的 RTL-to-GDS 流程（`--preset` 仅覆盖本次运行） |
| `ecc status` | 快速查看 run/步骤进度概要 |
| `ecc log [step]` | 显示可用日志或步骤日志内容 |
| `ecc config [step]` | 显示解析后的项目或步骤配置 |
| `ecc param` | 管理参数覆盖（`list`、`show`、`set`、`unset`、`diff`） |
| `ecc pdk` | 管理路径和校验 PDK（`set-root`、`show`、`verify`、`inspect`、`unset`） |
| `ecc project` | 编辑 `ecc.toml` 中的项目声明（`set`、`unset`、`add`、`remove`、`show`） |
| `ecc flow` | 查看、校验流程或编辑步骤选择 |
| `ecc macro` | 管理手工宏单元摆放 |
| `ecc process` | 检查、取消或核对运行进程 |
| `ecc workspace` | 创建、分支、检查、修复或刷新 workspace |
| `ecc edit` | 查看和编辑版图走线与过孔 |
| `ecc defview` | 从 DEF 生成几何数据 |
| `ecc signoff` | 检查签核就绪度并导出签核包 |
| `ecc report` | 生成设计总结、QoR 对比和签核清单，查看步骤证据 |
| `ecc report snapshot` | 将已提交的 Engineering Snapshot 保存为工作区外的新 JSON 文件 |
| `ecc report project` | 按已有 QoR 分数降序列出全部工作区及 flow、step、checker 状态矩阵 |
| `ecc report tuning` | [项目调优，比较实测 PPA、选择下一轮实验并预览资源开销](docs/guides/project-tuning.md) |
| `ecc compare run` | 只读比较两份保存的 Engineering Snapshot JSON，不启动 EDA |
| `ecc sweep` | 执行确定性参数扫描 |
| `ecc explore` | 排序、导出或提升扫描候选方案 |
| `ecc diagnose run` | 诊断工作区故障并查看恢复建议 |
| `ecc receipt` | 汇总已有实验证据 |
| `ecc repro` | 在沙箱中重放被隔离的执行记录 |
| `ecc reproducible` | 导出、检查或验证可复现证据包 |
| `ecc version` | 显示 ECC 运行时和组件版本 |
| `ecc gdsview` | 打开 workspace 指定 step 的 GDS 版图查看器 |
| `ecc chipview` | 打开 workspace 指定 step 的 geometry 版图数据 |
| `ecc check-update` | 检查指定测试渠道是否有更新 |
| `ecc fe ...` | 运行 ECC-FE RTL 前端；参数原样交给 `ecc-fe` |

两条估算命令都必须指定 `--project <dir>`。大多数命令支持
`--plain` 输出，便于脚本化。

在项目根目录执行时，`--project` 默认当前目录；在工作区根目录执行时，自动识别
父级项目与当前工作区，显式参数优先。外部工作区无法发现所属项目时，请显式传
`--project`。参数命令在工作区内默认操作该工作区；要操作项目级参数，请在项目
根目录执行。详见[用户指南 §1.1](docs/guides/ecc-user-guide.cn.md)。

可离线阅读 `ecc doc ug --lang cn`（用户指南）、`ecc doc config --lang cn`（配置参考）、
`ecc doc tutorial --lang cn`（入门教程）和 `ecc doc tuning --lang cn`（项目调优）。
原命令 `ecc report quality` 保留为 `ecc report tuning` 的兼容别名。

### 用现有工作区计划一次实验

在一个已登记的工作区里运行 `ecc report tuning`，先看实测 PPA 和每步资源开销。若想提高 Setup 余量，可以预览一项修改，并给 Hold 余量设下限。

```bash
ecc report tuning --objective sta_setup_wns \
  --constraint '{"metric":"sta_hold_wns","operator":">=","value":0.095,"unit":"ns"}' \
  --set timing_opt.hold_margin=0.05
```

两个数值只用于演示。`--set` 在此仅预览。参数合法时，既有实测仍可能让 ECC 撤回建议。用 `ecc doc tuning --lang cn` 查看[单参数对照与复跑示例](docs/guides/project-tuning.md)。

## 功能特性

- **完整 17 步 RTL-to-GDS 流程** - 综合、布图规划、PlaceOpt 布局/时钟树/布线优化、参数提取、时序分析与签核
- **开源 EDA 集成** - Yosys（综合）、ECC-PlaceOpt（布局、时钟树综合与布线优化）、ECC-Tools（布图规划、参数提取、时序分析与签核）、KLayout（查看器）
- **CLI 自动化** - 可脚本化的命令行流程执行
- **便携部署** - ecosup 签名快照（Cloudflare R2 / GitHub Releases / CNB）或 Nix

## 🛠️ 集成工具

| 工具 | 用途 | 状态 |
|------|------|------|
| [Yosys](https://github.com/YosysHQ/yosys) | RTL 综合 | ✅ |
| [ECC-PlaceOpt](https://github.com/openecos-projects/ecc-placeopt) | 布局、时钟树综合与布线优化 | ✅ |
| [ECC-Tools](https://github.com/openecos-projects/ecc-tools) | 物理设计后端（布图规划、参数提取、时序分析与签核） | ✅ |
| [KLayout](https://www.klayout.de/) | 版图查看 | ✅ |

## 文档

- [文档索引](docs/index.md) - 完整导航
- [开发指南](docs/development.cn.md) - 配置和工作流
- [示例](docs/examples/) - 使用示例

## 参与贡献

欢迎贡献！贡献规则与评审要求见 [CONTRIBUTING.md](CONTRIBUTING.md)，环境搭建见 [开发指南](docs/development.cn.md)。

## 致谢

特别感谢以下开源项目：

- [Yosys](https://github.com/YosysHQ/yosys) - RTL 综合
- [ECC-PlaceOpt](https://github.com/openecos-projects/ecc-placeopt) - 布局、时钟树综合与布线优化
- [ECC-Tools](https://github.com/openecos-projects/ecc-tools) - 物理设计后端
- [KLayout](https://www.klayout.de/) - 版图查看器
- [nixpkgs](https://github.com/NixOS/nixpkgs) - Nix 包合集

<div align="center">

**Built by the ECOS Team**

[报告问题](https://github.com/openecos-projects/ecc/issues) · [讨论交流](https://github.com/openecos-projects/ecc/discussions)

</div>
